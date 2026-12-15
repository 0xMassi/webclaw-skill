import csv
import http.server
import importlib.util
import json
import os
import pathlib
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_script(name):
    path = ROOT / "skills" / "lead-enrichment" / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"lead_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


find = load_script("find")
enrich = load_script("enrich")


class LeadScriptSafetyTests(unittest.TestCase):
    def test_skip_host_matching_requires_a_domain_boundary(self):
        self.assertTrue(find.host_matches("reddit.com", "reddit.com"))
        self.assertTrue(find.host_matches("www.reddit.com", "reddit.com"))
        self.assertFalse(find.host_matches("notreddit.com", "reddit.com"))
        self.assertFalse(find.host_matches("reddit.com.evil.example", "reddit.com"))

    def test_csv_formula_prefixes_are_escaped(self):
        for module in (find, enrich):
            for value in ("=1+1", "+cmd", "-2+3", "@SUM(A1)", "\t=1", "\r=1"):
                with self.subTest(module=module.__name__, value=value):
                    self.assertEqual(module.csv_safe(value), "'" + value)
            self.assertEqual(module.csv_safe("https://example.com"), "https://example.com")
            self.assertEqual(module.csv_safe(None), "")


class StubAPI:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                stub.requests.append((self.path, json.loads(self.rfile.read(length) or b"{}")))
                status, headers, body, delay = stub.responses.pop(0) if stub.responses else (200, {}, {}, 0)
                if delay:
                    threading.Event().wait(delay)
                payload = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    for key, value in headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        for module in (find, enrich):
            patcher = mock.patch.object(module.time, "sleep", self.sleeps.append)
            patcher.start()
            self.addCleanup(patcher.stop)

    def stub(self, responses):
        api = StubAPI(responses)
        self.addCleanup(api.close)
        mock.patch.object(find, "API", api.url).start()
        mock.patch.object(enrich, "API", api.url + "/extract").start()
        self.addCleanup(mock.patch.stopall)
        return api

    def test_client_timeout_on_billable_post_is_not_retried(self):
        api = self.stub([(200, {}, {"data": {}}, 1.5)])
        for module in (find, enrich):
            mock.patch.object(module, "TIMEOUT", 0.3).start()
        _, err = enrich.enrich_one("k", "https://a.example", {})
        self.assertTrue(err)
        self.assertEqual(len(api.requests), 1)

    def test_429_sleeps_for_capped_retry_after_then_retries(self):
        api = self.stub([
            (429, {"Retry-After": "7"}, {}, 0),
            (429, {"Retry-After": "9999"}, {}, 0),
            (200, {}, {"data": {"companies": []}}, 0),
        ])
        data, err = find.call("k", "extract", {"url": "https://a.example"})
        self.assertEqual(err, "")
        self.assertEqual(data, {"data": {"companies": []}})
        self.assertEqual(len(api.requests), 3)
        self.assertEqual(self.sleeps, [7.0, float(find.RETRY_AFTER_CAP)])

    def test_5xx_is_retried_and_4xx_is_not(self):
        api = self.stub([(502, {}, {}, 0), (200, {}, {"data": {"x": 1}}, 0)])
        self.assertEqual(enrich.enrich_one("k", "https://a.example", {}), ({"x": 1}, ""))
        self.assertEqual(len(api.requests), 2)
        api.requests.clear()
        api.responses = [(400, {}, {}, 0), (200, {}, {}, 0)]
        self.assertEqual(enrich.enrich_one("k", "https://a.example", {}), ({}, "HTTP 400"))
        self.assertEqual(len(api.requests), 1)

    def test_connection_refused_is_retried(self):
        mock.patch.object(find, "API", f"http://127.0.0.1:{free_port()}").start()
        self.addCleanup(mock.patch.stopall)
        _, err = find.call("k", "extract", {})
        self.assertTrue(err)
        self.assertEqual(len(self.sleeps), find.MAX_ATTEMPTS - 1)


class OutputRobustnessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"WEBCLAW_API_KEY": "k"}).start()
        mock.patch("builtins.print").start()

    def run_main(self, module, api, argv):
        mock.patch.object(module, "API", api).start()
        mock.patch.object(sys, "argv", [module.__name__] + argv).start()
        module.main()

    def test_enrich_survives_ragged_rows_and_non_string_output(self):
        src = os.path.join(self.tmp.name, "v1.2", "leads")
        os.makedirs(os.path.dirname(src))
        with open(src, "w") as f:
            f.write("website,name\na.example,A,extra\n\n")
        api = StubAPI([(200, {}, {"data": {"company_name": 42, "social_links": [1, None]}}, 0)] * 3)
        self.addCleanup(api.close)
        self.run_main(enrich, api.url + "/extract", [src])
        with open(src + "-enriched.csv", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["company_name"], "42")

    def test_find_writes_rows_as_they_arrive_and_honours_max(self):
        out = os.path.join(self.tmp.name, "leads.csv")
        companies = [{"name": n, "website_or_profile_url": f"{n}.example", "one_liner": 7} for n in "abc"]
        api = StubAPI([
            (200, {}, {"data": {"companies": companies + [{"name": 5}, "junk"]}}, 0),
            (500, {}, {}, 0),
            (500, {}, {}, 0),
            (500, {}, {}, 0),
        ])
        self.addCleanup(api.close)
        mock.patch.object(find.time, "sleep", lambda s: None).start()
        self.run_main(find, api.url, ["--url", "https://l.example", "--url", "https://m.example", "--max", "2", "--out", out])
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["name"] for r in rows], ["a", "b"])
        self.assertEqual(rows[0]["one_liner"], "7")
        self.assertEqual(len(api.requests), 1)

    def test_find_keeps_rows_already_written_when_a_later_listing_crashes(self):
        out = os.path.join(self.tmp.name, "leads.csv")
        row = {"name": "a", "website": "a.example", "one_liner": "", "source": "s"}
        mock.patch.object(find, "companies_from_listing", side_effect=[[row], KeyboardInterrupt]).start()
        with self.assertRaises(KeyboardInterrupt):
            self.run_main(find, "http://unused", ["--url", "https://l.example", "--url", "https://m.example", "--out", out])
        with open(out, newline="") as f:
            self.assertEqual([r["name"] for r in csv.DictReader(f)], ["a"])


if __name__ == "__main__":
    unittest.main()
