import importlib.util
import io
import json
import pathlib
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

    def test_enrich_one_uses_unified_scrape_extract(self):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode())
            return io.BytesIO(json.dumps({"extract": {"company_name": "Acme"}}).encode())

        with mock.patch.object(enrich.urllib.request, "urlopen", side_effect=fake_urlopen):
            data, err = enrich.enrich_one("wc_test", "https://acme.example", {"type": "object"})

        self.assertEqual(err, "")
        self.assertEqual(captured["url"], "https://api.webclaw.io/v1/scrape")
        self.assertEqual(
            captured["body"],
            {
                "url": "https://acme.example",
                "formats": ["extract"],
                "extract": {"schema": {"type": "object"}},
            },
        )
        self.assertEqual(data, {"company_name": "Acme"})

    def test_companies_from_listing_uses_unified_scrape_extract(self):
        captured = {}

        def fake_call(api_key, path, body):
            captured["path"] = path
            captured["body"] = body
            return {
                "extract": {
                    "companies": [
                        {
                            "name": "Acme",
                            "website_or_profile_url": "https://acme.example",
                            "one_liner": "Fast extraction",
                        }
                    ]
                }
            }, ""

        with mock.patch.object(find, "call", side_effect=fake_call):
            rows = find.companies_from_listing("wc_test", "https://dir.example/tools")

        self.assertEqual(captured["path"], "scrape")
        self.assertEqual(captured["body"]["formats"], ["extract"])
        self.assertEqual(captured["body"]["extract"], {"schema": find.LISTING_SCHEMA})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Acme")
        self.assertEqual(rows[0]["website"], "https://acme.example")


if __name__ == "__main__":
    unittest.main()
