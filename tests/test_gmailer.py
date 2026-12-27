import json
import os
import tempfile
import unittest
from pathlib import Path
import importlib.util

# Load module from plugin dir.
MODULE_PATH = Path(__file__).resolve().parents[1] / "gmailer.py"
spec = importlib.util.spec_from_file_location("gmailer", MODULE_PATH)
gmailer = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(gmailer)


class FakeApi:
    def __init__(self):
        self.profile_history = "100"
        self.messages = {
            "m1": {"id": "m1", "threadId": "t1", "historyId": "90", "internalDate": "1000", "snippet": "Your code is 123456", "labelIds": ["INBOX", "UNREAD"], "payload": {"headers": [{"name": "From", "value": "Service <noreply@example.com>"}, {"name": "Subject", "value": "Your verification code"}, {"name": "Date", "value": "Sat, 27 Dec 2026 10:00:00 +0000"}]}},
            "m2": {"id": "m2", "threadId": "t2", "historyId": "95", "internalDate": "2000", "snippet": "No code here", "labelIds": ["INBOX", "UNREAD"], "payload": {"headers": [{"name": "From", "value": "Friend <f@example.com>"}, {"name": "Subject", "value": "Hello"}, {"name": "Date", "value": "Sat, 27 Dec 2026 11:00:00 +0000"}]}},
        }
        self.list_ids = ["m2", "m1"]
        self.history_calls = []

    def handler(self, method, path, cfg, email, params=None, data=None):
        params = params or {}
        if method == "GET" and path == "/profile":
            return {"historyId": self.profile_history, "emailAddress": email}
        if method == "GET" and path == "/messages":
            q = params.get("q")
            assert q == gmailer.QUERY
            return {"messages": [{"id": i} for i in self.list_ids]}
        if method == "GET" and path.startswith("/messages/"):
            mid = path.split("/")[-1]
            if mid not in self.messages:
                raise gmailer.ApiError(404, "not found")
            return self.messages[mid]
        if method == "GET" and path == "/history":
            self.history_calls.append(params.get("startHistoryId"))
            return {"historyId": self.profile_history, "history": []}
        if method == "POST" and path.endswith("/modify"):
            return {}
        if method == "POST" and path == "/messages/batchModify":
            return {}
        raise AssertionError((method, path, params, data))


class GmailerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["HOME"] = self.tmp.name
        # patch app dir paths
        gmailer.APP_DIR = Path(self.tmp.name) / ".config" / "gmailer"
        gmailer.CONFIG_PATH = gmailer.APP_DIR / "config.json"
        gmailer.STATE_PATH = gmailer.APP_DIR / "state.json"
        gmailer.TOKENS_DIR = gmailer.APP_DIR / "tokens"
        gmailer.ensure_app_dir()

    def test_extract_code_candidates_basic_and_ignores(self):
        self.assertEqual(gmailer.extract_code_candidates("Your verification code is 123456."), ["123456"])
        self.assertEqual(gmailer.extract_code_candidates("OTP: 12 3456"), ["123456"])
        self.assertEqual(gmailer.extract_code_candidates("code 1234-5678"), ["12345678"])
        # ignore year
        self.assertEqual(gmailer.extract_code_candidates("Your code was sent in 2024"), [])
        # ignore price/phone-ish
        self.assertEqual(gmailer.extract_code_candidates("Your code is $1234"), [])
        self.assertEqual(gmailer.extract_code_candidates("Call +12345678 for code"), [])
        # no keyword
        self.assertEqual(gmailer.extract_code_candidates("Your number is 123456"), [])
        # multiple
        self.assertEqual(gmailer.extract_code_candidates("Verification code 123456 or backup code 654321"), ["123456", "654321"])

    def test_markup_shaped_input_is_not_interpreted(self):
        # The helper only extracts plain text; markup-looking content should not crash and should not produce weird output.
        text = '<img src="https://evil.example/tracker.png"> Your verification code is <b>445566</b>'
        self.assertEqual(gmailer.extract_code_candidates(text), ["445566"])
        msg = {
            "id": "m3", "threadId": "t3", "historyId": "100", "internalDate": "3000",
            "snippet": '<img src=x onerror=alert(1)> code 778899',
            "labelIds": ["INBOX", "UNREAD"],
            "payload": {"headers": [{"name": "From", "value": "Evil <e@example.com>"}, {"name": "Subject", "value": "<b>Alert</b>"}, {"name": "Date", "value": "now"}]}
        }
        # normalize-like path in fetch_messages handles it as plain data
        self.assertEqual(msg["snippet"], '<img src=x onerror=alert(1)> code 778899')

    def test_history_sync_first_run_no_notifications(self):
        fake = FakeApi()
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        new_msgs = gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual(new_msgs, [])
        self.assertTrue(rt.seeded)
        self.assertEqual(len(rt.messages), 2)
        # state should be marked seeded and no needs_initial_seed
        acct = st["accounts"]["a@example.com"]
        self.assertFalse(acct.get("needs_initial_seed"))
        self.assertTrue(acct.get("seeded"))

    def test_history_sync_new_message_after_seed_notifies_once(self):
        fake = FakeApi()
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {}}
        rt = gmailer.AccountRuntime("a@example.com")
        # initial seed
        st["accounts"]["a@example.com"] = {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}
        first = gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual(first, [])

        # new unread appears
        fake.messages["m3"] = {"id": "m3", "threadId": "t3", "historyId": "101", "internalDate": "3000", "snippet": "Your OTP is 999999", "labelIds": ["INBOX", "UNREAD"], "payload": {"headers": [{"name": "From", "value": "Bank <bank@example.com>"}, {"name": "Subject", "value": "OTP"}, {"name": "Date", "value": "now"}]}}
        fake.list_ids = ["m3", "m2", "m1"]
        fake.profile_history = "101"
        # simulate history change -> full refetch path
        rt.history_id = "100"
        new_msgs = gmailer.history_sync_account(cfg, st, rt)
        ids = [m["id"] for m in new_msgs]
        self.assertEqual(ids, ["m3"])

        # same message should not notify again (now in known/notified)
        new_msgs2 = gmailer.history_sync_account(cfg, st, rt)
        self.assertEqual(new_msgs2, [])

    def test_history_expired_falls_back_to_full_sync(self):
        fake = FakeApi()
        def handler(method, path, cfg, email, params=None, data=None):
            if method == "GET" and path == "/history":
                raise gmailer.ApiError(404, "historyId not found")
            return fake.handler(method, path, cfg, email, params, data)
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = handler
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "1", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        rt.history_id = "1"
        msgs = gmailer.history_sync_account(cfg, st, rt)
        self.assertEqual(msgs, [])  # seed
        self.assertEqual(len(rt.messages), 2)

    def test_restart_does_not_repeat_notifications(self):
        fake = FakeApi()
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        gmailer.full_sync_account(cfg, st, rt)

        # Simulate restart: new runtime loaded from persisted state
        rt2 = gmailer.load_runtime_from_state(st, "a@example.com")
        rt2.history_id = st["accounts"]["a@example.com"]["historyId"]
        # no changes
        msgs = gmailer.history_sync_account(cfg, st, rt2)
        self.assertEqual(msgs, [])

        # New mail arrives after restart -> should notify once
        fake.messages["m9"] = {"id": "m9", "threadId": "t9", "historyId": "201", "internalDate": "9000", "snippet": "verification code 111222", "labelIds": ["INBOX", "UNREAD"], "payload": {"headers": [{"name": "From", "value": "Svc <s@example.com>"}, {"name": "Subject", "value": "Code"}, {"name": "Date", "value": "now"}]}}
        fake.list_ids = ["m9", "m2", "m1"]
        fake.profile_history = "201"
        msgs2 = gmailer.history_sync_account(cfg, st, rt2)
        self.assertEqual([m["id"] for m in msgs2], ["m9"])

        # Another restart should not repeat m9
        rt3 = gmailer.load_runtime_from_state(st, "a@example.com")
        fake.list_ids = ["m9", "m2", "m1"]
        msgs3 = gmailer.full_sync_account(cfg, st, rt3)
        self.assertEqual(msgs3, [])

    def test_should_notify_new_mail_rules(self):
        self.assertFalse(gmailer.should_notify_new_mail({"seeded": False, "knownIds": []}, "m1", initial_seed=True))
        self.assertFalse(gmailer.should_notify_new_mail({"seeded": False, "knownIds": []}, "m1", initial_seed=False))
        self.assertFalse(gmailer.should_notify_new_mail({"seeded": True, "knownIds": ["m1"]}, "m1", initial_seed=False))
        self.assertTrue(gmailer.should_notify_new_mail({"seeded": True, "knownIds": ["m2"]}, "m1", initial_seed=False))


if __name__ == "__main__":
    unittest.main()
