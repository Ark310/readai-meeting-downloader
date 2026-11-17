"""Offline unit tests for readai_core (standard library only, no network, no Read AI account).

Run from the repo root:  python -m unittest discover -s tests -v
"""
import os
import struct
import sys
import tempfile
import unittest
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import readai_core as core  # noqa: E402


def ms(y, mo, d, h=9, mi=0):
    return int(datetime(y, mo, d, h, mi).timestamp() * 1000)


class NamingTests(unittest.TestCase):
    def test_safe_name_strips_windows_invalid_characters(self):
        self.assertEqual(core.safe_name('Q4: Plan / Review? <draft>'), "Q4 Plan Review draft")
        self.assertEqual(core.safe_name("   ...  "), "Untitled")
        self.assertEqual(core.safe_name(None), "Untitled")

    def test_assign_names_dates_and_collisions(self):
        meetings = [
            {"id": "aaaaaa111111", "title": "Weekly Sync", "start_time_ms": ms(2026, 10, 19, 9)},
            {"id": "bbbbbb222222", "title": "Weekly Sync", "start_time_ms": ms(2026, 10, 19, 14, 30)},
            {"id": "cccccc333333", "title": "Kickoff", "start_time_ms": ms(2026, 10, 20, 11)},
        ]
        names = core.assign_names(meetings)
        self.assertEqual(names["cccccc333333"], "20-October-2026 - Kickoff")
        self.assertEqual(names["aaaaaa111111"], "19-October-2026 - Weekly Sync (0900)")
        self.assertEqual(names["bbbbbb222222"], "19-October-2026 - Weekly Sync (1430)")
        self.assertEqual(len(set(names.values())), 3)


class ClassifierTests(unittest.TestCase):
    def setUp(self):
        self.rules = core.parse_rules("# comment\nacme = Acme Corp\n@globex.com = Globex\nbroken line\n= nothing\n")

    def test_parse_rules(self):
        self.assertEqual(self.rules, [("acme", "Acme Corp"), ("@globex.com", "Globex")])

    def test_rules_win_over_domains(self):
        c = core.Classifier(["contoso.example"], self.rules)
        m = {"title": "ACME onboarding", "participants": [{"email": "a@initech.example"}]}
        self.assertEqual(c.classify(m), "Acme Corp")
        m = {"title": "Call", "participants": [{"email": "x@globex.com"}]}
        self.assertEqual(c.classify(m), "Globex")

    def test_most_common_external_domain(self):
        c = core.Classifier(["@contoso.example"], [])
        m = {"title": "Review", "participants": [
            {"email": "me@contoso.example"}, {"email": "a@fabrikam-bank.co.uk"},
            {"email": "b@fabrikam-bank.co.uk"}, {"email": "c@northwind.example"},
            {"email": "someone@gmail.com"}]}
        self.assertEqual(c.classify(m), "Fabrikam Bank")

    def test_internal_unsorted_and_subdomains(self):
        c = core.Classifier(["contoso.example"], [])
        self.assertEqual(c.classify({"participants": [{"email": "a@mail.contoso.example"}]}), "Internal")
        self.assertEqual(c.classify({"participants": []}), "Unsorted")
        self.assertEqual(c.classify({"participants": [{"email": "me@outlook.com"}]}), "Unsorted")

    def test_domain_label(self):
        self.assertEqual(core.domain_label("acme-corp.com"), "Acme Corp")
        self.assertEqual(core.domain_label("woodgrove.co.uk"), "Woodgrove")


class RenderingTests(unittest.TestCase):
    def test_transcript_is_written_in_speaking_order(self):
        start = ms(2026, 10, 19, 9)
        t = {"turns": [
            {"speaker": {"name": "Sam"}, "text": "second", "start_time_ms": start + 65_000},
            {"speaker": {"name": "Alex"}, "text": "first", "start_time_ms": start + 5_000},
        ]}
        self.assertEqual(core.render_transcript(t, start), "[00:00:05] Alex: first\n[00:01:05] Sam: second\n")

    def test_fix_transcript_order_reverses_only_newest_first_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.txt")
            with open(p, "w", encoding="utf-8") as f:
                f.write("[00:01:00] B: later\n[00:00:10] A: earlier\n")
            self.assertTrue(core.fix_transcript_order(p))
            with open(p, encoding="utf-8") as f:
                self.assertTrue(f.read().startswith("[00:00:10] A"))
            self.assertFalse(core.fix_transcript_order(p))  # idempotent

    def test_report_contains_metadata_and_sections(self):
        m = {"title": "Kickoff", "start_time_ms": ms(2026, 10, 20, 11), "end_time_ms": ms(2026, 10, 20, 11, 45),
             "summary": "Agreed scope.", "action_items": [{"text": "Send plan", "assignee": {"name": "Priya"}}]}
        out = core.render_report(m, "Acme Corp")
        self.assertIn("# Kickoff", out)
        self.assertIn("- **Duration**: 45 min", out)
        self.assertIn("- **Client**: Acme Corp", out)
        self.assertIn("## Action Items", out)
        self.assertIn("Send plan — (Priya)", out)

    def test_redact_masks_addresses_but_keeps_domain(self):
        self.assertEqual(core._redact("mail jordan.lee@northwind.example now"), "mail [email@northwind.example] now")

    def test_find_url_accepts_several_shapes(self):
        self.assertEqual(core.find_url("https://x.example/r.mp4"), "https://x.example/r.mp4")
        self.assertEqual(core.find_url({"download_url": "https://x.example/a"}), "https://x.example/a")
        self.assertEqual(core.find_url([{"meta": 1}, {"url": "https://x.example/b"}]), "https://x.example/b")
        self.assertIsNone(core.find_url("not a url"))


def box(kind, payload=b""):
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


class Mp4Tests(unittest.TestCase):
    def _write(self, d, name, data):
        p = os.path.join(d, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def test_detects_fragmented_mp4(self):
        with tempfile.TemporaryDirectory() as d:
            frag = self._write(d, "a.mp4", box(b"ftyp", b"isom") + box(b"moov") + box(b"moof") + box(b"mdat", b"x"))
            flat = self._write(d, "b.mp4", box(b"ftyp", b"isom") + box(b"moov") + box(b"mdat", b"x"))
            other = self._write(d, "c.txt", box(b"moof"))
            self.assertTrue(core.is_fragmented_mp4(frag))
            self.assertFalse(core.is_fragmented_mp4(flat))
            self.assertFalse(core.is_fragmented_mp4(other))


class SecureStoreTests(unittest.TestCase):
    def test_round_trip_and_encrypted_on_windows(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "credentials.bin")
            store = core.SecureStore(path)
            self.assertEqual(store.load(), {})
            data = {"client_id": "YOUR_CLIENT_ID_HERE", "refresh_token": "fake-test-token"}
            store.save(data)
            self.assertEqual(store.load(), data)
            with open(path, "rb") as f:
                raw = f.read()
            if sys.platform == "win32":
                self.assertNotIn(b"fake-test-token", raw)


if __name__ == "__main__":
    unittest.main()
