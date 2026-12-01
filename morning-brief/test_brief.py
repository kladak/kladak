from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import adapters
import brief

NOW = datetime(2026, 12, 1, 6, 30, tzinfo=ZoneInfo("America/Chicago"))
INBOUND = {"thread_id": "a", "direction": "in", "at": "2026-12-01T11:10:00Z",
           "subject": "Interview", "sender": "Sam <sam@example.test>", "message_id": "<one@example.test>"}
DECISION = {"id": "send", "title": "Approve outreach", "category": "outreach",
            "priority": "interviews", "status": "ready"}


class MorningBriefTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.config = {"sources": []}

    def source(self, kind, items, label=None, timestamp=NOW, **extra):
        label = label or kind
        path = self.base / f"{label}.json"
        path.write_text(json.dumps({"items": items, "refreshed_at": timestamp.isoformat()}))
        self.config["sources"].append({"kind": kind, "label": label, "export": path.name, **extra})

    def snapshot(self):
        return brief.build(self.config, self.base, NOW)

    def test_reply_detection_ignores_drafts_and_respects_latest_sent_reply(self):
        outbound = dict(INBOUND, direction="out", at="2026-12-01T11:20:00Z")
        reopened = dict(INBOUND, at="2026-12-01T11:30:00Z")
        self.assertEqual(list(brief.reply_candidates([INBOUND, outbound], "Career")), [])
        self.assertEqual(len(list(brief.reply_candidates([INBOUND, dict(outbound, draft=True)], "Career"))), 1)
        self.assertEqual(len(list(brief.reply_candidates([INBOUND, outbound, reopened], "Career"))), 1)
        for item in [dict(INBOUND, needs_reply=False), dict(INBOUND, inbox=False)]:
            self.assertEqual(list(brief.reply_candidates([item], "Career")), [])

    def test_automated_email_exclusion(self):
        for changes in [{"sender": "no-reply+job@example.test"}, {"list_id": "abc"},
                        {"precedence": "bulk"}, {"auto_submitted": "auto-replied"}, {"automated": True}]:
            with self.subTest(changes=changes):
                self.assertEqual(list(brief.reply_candidates([dict(INBOUND, **changes)], "Career")), [])

    def test_cross_account_dedupe_with_id_and_metadata_fallback(self):
        for message_id in (INBOUND["message_id"], None):
            first = dict(INBOUND, message_id=message_id)
            second = dict(first, thread_id="other", at="2026-12-01T05:10:00-06:00")
            mail = brief.dedupe_mail([*brief.reply_candidates([first], "Career"),
                                     *brief.reply_candidates([second], "Personal")])
            self.assertEqual(len(mail), 1)
            self.assertEqual(mail[0]["accounts"], ["Career", "Personal"])

    def test_calendar_uses_local_dates_and_all_day_exclusive_end(self):
        rows = brief.calendar_rows([
            {"title": "Late", "start": "2026-12-02T02:00:00Z"},
            {"title": "All day", "start": "2026-12-01", "end": "2026-12-02"},
            {"title": "Overnight", "start": "2026-12-02T05:00:00Z", "end": "2026-12-02T07:00:00Z"},
        ], NOW)
        self.assertEqual([(r["date"], r["time"]) for r in rows],
                         [("2026-12-01", "All day"), ("2026-12-01", "8:00 PM"),
                          ("2026-12-01", "11:00 PM"), ("2026-12-02", "Continues")])

    def test_stale_and_missing_never_render_empty_counts(self):
        self.source("queue", [DECISION], timestamp=NOW - timedelta(days=2))
        snapshot = self.snapshot()
        self.assertIsNone(snapshot["queue_count"])
        self.assertEqual({s["state"] for s in snapshot["sources"]}, {"missing", "stale"})
        html = brief.render(snapshot)
        self.assertNotIn("Showing 0 of 0", html)
        self.assertNotIn("No events.", html)
        self.assertIn("Source data incomplete", html)

    def test_hold_blocks_even_when_queue_marks_ready(self):
        self.source("queue", [DECISION])
        self.source("holds", [{"item_id": "send", "title": "Draft held", "reason": "Review needed"}])
        snapshot = self.snapshot()
        self.assertIsNone(snapshot["priority"])
        self.assertEqual(snapshot["queue"][0]["status"], "blocked")
        self.assertIn("Review needed", brief.render(snapshot))

    def test_missing_holds_make_ready_unverified(self):
        self.source("queue", [DECISION])
        self.assertEqual(self.snapshot()["queue"][0]["status"], "unverified")
        self.assertIsNone(self.snapshot()["priority"])

    def test_stale_holds_display_last_known_and_block(self):
        self.source("queue", [DECISION])
        self.source("holds", [{"item_id": "send", "title": "Draft held", "reason": "Review needed"}],
                    timestamp=NOW - timedelta(days=2))
        snapshot = self.snapshot()
        self.assertEqual(snapshot["queue"][0]["status"], "blocked")
        self.assertIn("Last known", brief.render(snapshot))
        self.assertIn("Source data incomplete", brief.render(snapshot))

    def test_html_escapes_every_input_including_account_labels(self):
        payload = '<img src=x onerror="alert(1)">'
        self.source("mail", [dict(INBOUND, subject=payload)], label="mail")
        self.config["sources"][0]["label"] = payload
        self.source("queue", [dict(DECISION, title=payload, detail=payload)])
        self.source("holds", [])
        html = brief.render(self.snapshot())
        self.assertNotIn(payload, html)
        self.assertIn("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;", html)

    def test_secret_and_body_exclusion(self):
        self.source("mail", [dict(INBOUND, body="PRIVATE-BODY", credentials="PRIVATE-KEY")],
                    google_token_env="CAREER_TOKEN")
        with patch.dict("os.environ", {"CAREER_TOKEN": "PRIVATE-TOKEN"}):
            snapshot = self.snapshot()
        for artifact in (json.dumps(snapshot), brief.render(snapshot)):
            self.assertNotIn("PRIVATE-", artifact)
            self.assertNotIn("CAREER_TOKEN", artifact)
            self.assertNotIn("message_id", artifact)

    def test_fresh_export_wins_and_stale_export_uses_google(self):
        self.source("calendar", [], google_token_env="CAL_TOKEN")
        with patch("adapters.google", return_value=(NOW.isoformat(), [])) as google:
            self.snapshot()
            google.assert_not_called()
            (self.base / "calendar.json").write_text(json.dumps({
                "refreshed_at": (NOW - timedelta(days=2)).isoformat(), "items": []}))
            snapshot = self.snapshot()
            google.assert_called_once_with("calendar", "CAL_TOKEN", NOW)
            self.assertTrue(snapshot["complete"]["calendar"])

    def test_google_gmail_requests_metadata_fields_only(self):
        replies = [{"threads": [{"id": "thread"}]}, {"messages": []}]
        with patch("adapters.google_get", side_effect=replies) as get:
            self.assertEqual(list(adapters.mailbox("token", NOW)), [])
        self.assertEqual(get.call_args.kwargs["format"], "metadata")
        self.assertEqual(get.call_args.kwargs["fields"], "messages(internalDate,labelIds,payload(headers))")

    def test_demo_cli_writes_private_artifacts_outside_repo(self):
        result = subprocess.run([sys.executable, str(brief.ROOT / "brief.py"), "--demo",
                                 "--output", str(self.base)], check=True, capture_output=True)
        snapshot = json.loads((self.base / "snapshot.json").read_text())
        self.assertIn(b"index.html", result.stdout)
        self.assertEqual(snapshot["mode"], "demo")
        self.assertEqual((self.base / "snapshot.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(snapshot["mail"]), 5)
        self.assertEqual(len(snapshot["queue"]), 5)
        self.assertEqual(snapshot["queue_count"], 6)

    def test_cli_rejects_repo_output(self):
        result = subprocess.run([sys.executable, str(brief.ROOT / "brief.py"), "--demo",
                                 "--output", str(brief.ROOT / "bad")], capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"outside any repository", result.stderr)


if __name__ == "__main__":
    unittest.main()
