import base64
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
            "m1": {
                "id": "m1", "threadId": "t1", "historyId": "90", "internalDate": "1000",
                "snippet": "Your code is 123456", "labelIds": ["INBOX", "UNREAD"],
                "payload": {"headers": [
                    {"name": "From", "value": "Service <noreply@example.com>"},
                    {"name": "Subject", "value": "Your verification code"},
                    {"name": "Date", "value": "Sat, 27 Dec 2026 10:00:00 +0000"},
                ]},
            },
            "m2": {
                "id": "m2", "threadId": "t2", "historyId": "95", "internalDate": "2000",
                "snippet": "No code here", "labelIds": ["INBOX", "UNREAD"],
                "payload": {"headers": [
                    {"name": "From", "value": "Friend <f@example.com>"},
                    {"name": "Subject", "value": "Hello"},
                    {"name": "Date", "value": "Sat, 27 Dec 2026 11:00:00 +0000"},
                ]},
            },
        }
        self.list_ids = ["m2", "m1"]
        self.history_calls = []
        self.modified = []
        self.batch_modified = []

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
            msg = self.messages[mid]
            if params.get("format") == "metadata":
                return {
                    "id": msg["id"], "threadId": msg.get("threadId", ""), "historyId": msg.get("historyId", ""),
                    "internalDate": msg.get("internalDate", ""), "labelIds": msg.get("labelIds", []),
                    "snippet": msg.get("snippet", ""), "payload": {"headers": msg.get("payload", {}).get("headers", [])},
                }
            # full
            return {
                "id": msg["id"], "threadId": msg.get("threadId", ""), "historyId": msg.get("historyId", ""),
                "internalDate": msg.get("internalDate", ""), "labelIds": msg.get("labelIds", []),
                "snippet": msg.get("snippet", ""), "payload": msg.get("payload", {}),
            }
        if method == "GET" and path == "/history":
            self.history_calls.append(params.get("startHistoryId"))
            return {"historyId": self.profile_history, "history": []}
        if method == "POST" and path.endswith("/modify"):
            self.modified.append((path, data))
            return {}
        if method == "POST" and path == "/messages/batchModify":
            self.batch_modified.append(data)
            return {}
        raise AssertionError((method, path, params, data))


class GmailerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["HOME"] = self.tmp.name
        # patch app dir paths
        gmailer.SENSITIVE_DIR = Path(self.tmp.name) / ".ssh" / "omarchy" / "gmailer"
        gmailer.STATE_DIR = Path(self.tmp.name) / ".local" / "state" / "omarchy" / "gmailer"
        gmailer.APP_DIR = gmailer.SENSITIVE_DIR  # backward compat in tests if referenced
        gmailer.CONFIG_PATH = gmailer.SENSITIVE_DIR / "config.json"
        gmailer.TOKENS_DIR = gmailer.SENSITIVE_DIR / "tokens"
        gmailer.STATE_PATH = gmailer.STATE_DIR / "state.json"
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
        self.assertEqual(gmailer.extract_code_candidates(gmailer._strip_html_to_text(text)), ["445566"])
        msg = {
            "id": "m3", "threadId": "t3", "historyId": "100", "internalDate": "3000",
            "snippet": '<img src=x onerror=alert(1)> code 778899',
            "labelIds": ["INBOX", "UNREAD"],
            "payload": {"headers": [{"name": "From", "value": "Evil <e@example.com>"}, {"name": "Subject", "value": "<b>Alert</b>"}, {"name": "Date", "value": "now"}]}
        }
        # normalize-like path in fetch_messages handles it as plain data
        self.assertEqual(msg["snippet"], '<img src=x onerror=alert(1)> code 778899')

    def test_strip_html_to_text_removes_tags_and_scripts(self):
        html = '<html><head><style>.x{color:red}</style></head><body>Hi<script>alert(1)</script><p>Your verification code is <b>123456</b>.</p><img src="https://evil.example/t.png"></body></html>'
        text = gmailer._strip_html_to_text(html)
        self.assertIn("Your verification code is 123456", text)
        self.assertNotIn("script", text.lower())
        self.assertNotIn("evil.example", text)
        self.assertNotIn("<", text)

    def test_code_action_one_code(self):
        fake = FakeApi()
        fake.messages["m1"]["payload"]["body"] = {"data": gmailer.b64url(b"Your verification code is 123456")}
        fake.messages["m1"]["payload"]["mimeType"] = "text/plain"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        self.assertEqual(gmailer.code_action_for_message(cfg, "a@example.com", "m1"), "copy")
        self.assertEqual(gmailer.codes_for_message(cfg, "a@example.com", "m1"), ["123456"])

    def test_code_action_no_code(self):
        fake = FakeApi()
        fake.messages["m2"]["payload"]["body"] = {"data": gmailer.b64url(b"Just saying hi")}
        fake.messages["m2"]["payload"]["mimeType"] = "text/plain"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        self.assertEqual(gmailer.code_action_for_message(cfg, "a@example.com", "m2"), "open")
        self.assertEqual(gmailer.codes_for_message(cfg, "a@example.com", "m2"), [])

    def test_code_action_several_codes(self):
        fake = FakeApi()
        fake.messages["m3"] = {
            "id": "m3", "threadId": "t3", "historyId": "100", "internalDate": "3000",
            "snippet": "codes", "labelIds": ["INBOX", "UNREAD"],
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "Svc <s@example.com>"},
                    {"name": "Subject", "value": "Codes"},
                    {"name": "Date", "value": "now"},
                ],
                "body": {"data": gmailer.b64url(b"Your verification code is 123456. Backup code: 654321.")},
            },
        }
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        self.assertEqual(gmailer.code_action_for_message(cfg, "a@example.com", "m3"), "choose")
        self.assertEqual(gmailer.codes_for_message(cfg, "a@example.com", "m3"), ["123456", "654321"])

    def test_code_only_in_body_not_snippet(self):
        fake = FakeApi()
        fake.messages["m4"] = {
            "id": "m4", "threadId": "t4", "historyId": "100", "internalDate": "3000",
            "snippet": "Open to view your message", "labelIds": ["INBOX", "UNREAD"],
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [
                    {"name": "From", "value": "Svc <s@example.com>"},
                    {"name": "Subject", "value": "Your sign-in"},
                    {"name": "Date", "value": "now"},
                ],
                "parts": [
                    {"mimeType": "text/plain", "body": {"data": gmailer.b64url(b"Hello")}},
                    {"mimeType": "text/html", "body": {"data": gmailer.b64url(b"<html><body><p>Use this verification code:</p><h2>445566</h2></body></html>")}},
                ],
            },
        }
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        self.assertEqual(gmailer.codes_for_message(cfg, "a@example.com", "m4"), ["445566"])
        self.assertEqual(gmailer.code_action_for_message(cfg, "a@example.com", "m4"), "copy")

    def test_fetch_failure_does_not_mark_read(self):
        fake = FakeApi()
        # make full fetch fail
        def handler(method, path, cfg, email, params=None, data=None):
            if method == "GET" and path.startswith("/messages/m1") and (params or {}).get("format") == "full":
                raise gmailer.ApiError(500, "boom")
            return fake.handler(method, path, cfg, email, params, data)
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = handler
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        gmailer.save_config(cfg)
        # pre-existing state file that must not be overwritten
        state_before = {"accounts": {"a@example.com": {"seeded": True, "historyId": "h", "knownIds": ["m1"]}}}
        gmailer.save_state(state_before)
        notified = []
        orig_notify = gmailer._notify_error
        gmailer._notify_error = lambda s, b: notified.append((s, b))
        self.addCleanup(setattr, gmailer, "_notify_error", orig_notify)
        rc = gmailer.cmd_notify_click(type("A", (), {"account": "a@example.com", "message_id": "m1"})())
        self.assertNotEqual(rc, 0)
        self.assertEqual(fake.batch_modified, [])
        self.assertEqual(fake.modified, [])
        # state unchanged
        self.assertEqual(gmailer.load_state(), state_before)
        self.assertTrue(any("Could not fetch email" in b for _, b in notified))

    def test_notify_click_no_code_opens_panel_without_marking_read(self):
        fake = FakeApi()
        fake.messages["m2"]["payload"]["mimeType"] = "text/plain"
        fake.messages["m2"]["payload"]["body"] = {"data": gmailer.b64url(b"Just hi")}
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        gmailer.save_config(cfg)
        state_before = {"accounts": {"a@example.com": {"seeded": True, "historyId": "keep", "knownIds": ["m2"]}}}
        gmailer.save_state(state_before)
        infos = []
        gmailer._notify_info = lambda s, b: infos.append((s, b))
        self.addCleanup(lambda: setattr(gmailer, "_notify_info", lambda *a, **k: None))
        summoned = []
        orig_summon = gmailer._summon_panel
        gmailer._summon_panel = lambda payload: (summoned.append(payload), True)[1]
        self.addCleanup(setattr, gmailer, "_summon_panel", orig_summon)
        rc = gmailer.cmd_notify_click(type("A", (), {"account": "a@example.com", "message_id": "m2", "action": "open"})())
        self.assertEqual(rc, 0)
        self.assertEqual(fake.batch_modified, [])
        self.assertEqual(fake.modified, [])
        # must not overwrite helper/daemon state file
        self.assertEqual(gmailer.load_state(), state_before)
        self.assertEqual(infos, [])
        self.assertEqual(summoned, [{"action": "open_message", "account": "a@example.com", "id": "m2"}])

    def test_notify_click_open_action_does_not_fetch_email(self):
        orig = gmailer.gmail_get_valid
        def fail(*args, **kwargs):
            raise AssertionError("open action should not fetch the email body")
        gmailer.gmail_get_valid = fail
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        gmailer.save_config(cfg)
        summoned = []
        orig_summon = gmailer._summon_panel
        gmailer._summon_panel = lambda payload: (summoned.append(payload), True)[1]
        self.addCleanup(setattr, gmailer, "_summon_panel", orig_summon)
        rc = gmailer.cmd_notify_click(type("A", (), {"account": "a@example.com", "message_id": "m2", "action": "open"})())
        self.assertEqual(rc, 0)
        self.assertEqual(summoned, [{"action": "open_message", "account": "a@example.com", "id": "m2"}])

    def test_notify_click_one_code_copies_without_marking_read(self):
        fake = FakeApi()
        fake.messages["m1"]["payload"]["mimeType"] = "text/plain"
        fake.messages["m1"]["payload"]["body"] = {"data": gmailer.b64url(b"Your verification code is 123456")}
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        gmailer.save_config(cfg)
        state_before = {"accounts": {"a@example.com": {"seeded": True, "historyId": "keep"}}}
        gmailer.save_state(state_before)
        copied = {}
        orig_copy = gmailer.copy_to_clipboard
        def fake_copy(text):
            copied["text"] = text
            return True, ""
        gmailer.copy_to_clipboard = fake_copy
        self.addCleanup(setattr, gmailer, "copy_to_clipboard", orig_copy)
        infos = []
        gmailer._notify_info = lambda s, b: infos.append((s, b))
        self.addCleanup(lambda: setattr(gmailer, "_notify_info", lambda *a, **k: None))
        rc = gmailer.cmd_notify_click(type("A", (), {"account": "a@example.com", "message_id": "m1"})())
        self.assertEqual(rc, 0)
        self.assertEqual(copied.get("text"), "123456")
        self.assertEqual(fake.batch_modified, [])
        self.assertEqual(fake.modified, [])
        self.assertEqual(gmailer.load_state(), state_before)

    def test_markup_shaped_input_does_not_break_code_extraction(self):
        fake = FakeApi()
        fake.messages["m5"] = {
            "id": "m5", "threadId": "t5", "historyId": "100", "internalDate": "3000",
            "snippet": "<b>code 121212</b>", "labelIds": ["INBOX", "UNREAD"],
            "payload": {
                "mimeType": "text/html",
                "headers": [
                    {"name": "From", "value": "Evil <e@example.com>"},
                    {"name": "Subject", "value": "<img src=x onerror=alert(1)> Verify"},
                    {"name": "Date", "value": "now"},
                ],
                "body": {"data": gmailer.b64url(b'<html><body><img src="https://evil.example/t.png"><p>Your verification code is <b>121212</b></p></body></html>')},
            },
        }
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        self.assertEqual(gmailer.codes_for_message(cfg, "a@example.com", "m5"), ["121212"])
        self.assertEqual(gmailer.code_action_for_message(cfg, "a@example.com", "m5"), "copy")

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
        self.assertFalse(gmailer.should_notify_new_mail({"seeded": False, "knownIds": []}, {"id": "m1", "internalDate": "100"}, initial_seed=True))
        self.assertFalse(gmailer.should_notify_new_mail({"seeded": False, "knownIds": []}, {"id": "m1", "internalDate": "100"}, initial_seed=False))
        self.assertFalse(gmailer.should_notify_new_mail({"seeded": True, "knownIds": ["m1"]}, {"id": "m1", "internalDate": "100"}, initial_seed=False))
        self.assertTrue(gmailer.should_notify_new_mail({"seeded": True, "knownIds": ["m2"]}, {"id": "m1", "internalDate": "100"}, initial_seed=False))

    def test_metadata_headers_encoded_as_repeated_params(self):
        # Gmail expects metadataHeaders=From&metadataHeaders=Subject..., not a
        # single encoded list. Otherwise payload/headers comes back empty and
        # notifications show "Unknown sender" / "(No subject)".
        captured = []

        class FakeResponse:
            def __init__(self, body):
                self._body = body
            def read(self):
                return self._body
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=None):
            captured.append(req.full_url)
            return FakeResponse(json.dumps({
                "id": "m1", "snippet": "Sent from my Samsung Galaxy smartphone.",
                "payload": {"headers": [
                    {"name": "From", "value": "shafaitzaman <s@example.com>"},
                    {"name": "Subject", "value": "Hi"},
                    {"name": "Date", "value": "Sat, 27 Dec 2026 10:00:00 +0000"},
                ]},
            }).encode("utf-8"))

        orig_urlopen = gmailer.urllib.request.urlopen
        orig_token = gmailer.get_valid_token
        gmailer.urllib.request.urlopen = fake_urlopen
        gmailer.get_valid_token = lambda cfg, email: {"access_token": "test-token"}
        self.addCleanup(setattr, gmailer.urllib.request, "urlopen", orig_urlopen)
        self.addCleanup(setattr, gmailer, "get_valid_token", orig_token)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        msg = gmailer.get_message_metadata(cfg, "a@example.com", "m1")
        self.assertIn("metadataHeaders=From&metadataHeaders=Subject&metadataHeaders=Date", captured[0])
        self.assertEqual(msg["from"], "shafaitzaman <s@example.com>")
        self.assertEqual(msg["subject"], "Hi")
        self.assertEqual(msg["date"], "Sat, 27 Dec 2026 10:00:00 +0000")

    def test_full_message_display_text_prefers_html_visible_text(self):
        # Preview shows the HTML part's visible text once (so link labels show
        # instead of raw hrefs from plain text), while code detection still
        # scans both alternatives.
        plain = base64.urlsafe_b64encode(b"Hello from plain text").decode().rstrip("=")
        html = base64.urlsafe_b64encode(b"<p>Hello from HTML</p>").decode().rstrip("=")
        fake = FakeApi()
        fake.messages["m1"]["payload"] = {
            "headers": [
                {"name": "From", "value": "Friend <f@example.com>"},
                {"name": "To", "value": "me@example.com"},
                {"name": "Subject", "value": "Hello"},
                {"name": "Date", "value": "Sat, 27 Dec 2026 10:00:00 +0000"},
            ],
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/plain", "body": {"data": plain}},
                {"mimeType": "text/html", "body": {"data": html}},
            ],
        }
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = fake.handler
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        msg = gmailer.get_message_full(cfg, "a@example.com", "m1")
        self.assertEqual(msg["to"], "me@example.com")
        self.assertEqual(msg["displayText"], "Hello from HTML")
        self.assertIn("Hello from plain text", msg["bodyText"])
        self.assertIn("Hello from HTML", msg["bodyText"])

    def test_html_display_text_preserves_paragraph_spacing(self):
        html = "<p>First paragraph</p><p>Second paragraph<br>with a line break</p><div>Third</div>"
        display = gmailer._strip_html_to_text(html, preserve_paragraphs=True)
        compact = gmailer._strip_html_to_text(html)
        self.assertEqual(display, "First paragraph\n\nSecond paragraph\nwith a line break\n\nThird")
        self.assertEqual(compact, "First paragraph\nSecond paragraph\nwith a line break\nThird")

    def test_html_display_payload_keeps_paragraph_breaks(self):
        html = base64.urlsafe_b64encode(b"<p>Hi there</p><p>Second line</p>").decode().rstrip("=")
        payload = {"mimeType": "text/html", "body": {"data": html}}
        self.assertEqual(gmailer.extract_text_from_payload(payload, display=True), "Hi there\n\nSecond line")
        self.assertEqual(gmailer.extract_text_from_payload(payload), "Hi there\nSecond line")

    def test_html_preview_rich_text_preserves_bold_and_font_sizes(self):
        html = (
            "<p>Hello <b>bold</b> and <strong>strong</strong> and <i>italic</i></p>"
            "<h1>Big heading</h1><h2>Heading</h2>"
            '<p style="font-size:24px;color:red">Big</p>'
            '<p style="font-size:72px">Huge</p>'
            '<font size="5">Larger</font>'
        )
        out = gmailer._html_to_preview_rich_text(html)
        self.assertIn("Hello <b>bold</b> and <b>strong</b> and <i>italic</i>", out)
        self.assertIn('<span style="font-size:20px;"><b>Big heading</b></span>', out)
        self.assertIn('<span style="font-size:18px;"><b>Heading</b></span>', out)
        self.assertIn('<span style="font-size:20px;">Big</span>', out)
        self.assertIn('<span style="font-size:20px;">Huge</span>', out)
        self.assertIn('<span style="font-size:17px;">Larger</span>', out)
        self.assertNotIn("color:red", out)
        self.assertNotIn("24px", out)
        self.assertNotIn("72px", out)

    def test_html_preview_rich_text_is_safe_and_keeps_line_breaks(self):
        html = (
            '<p>First</p><p><a href="https://example.com/a?x=1&amp;y=2">Click here</a> '
            '<a href="javascript:alert(1)">bad</a></p>'
            '<img src="https://evil.example/pixel.png"><script>alert(1)</script>'
            "<p>A<br>B</p><p></p><p></p><p></p><p>Last</p>"
        )
        out = gmailer._html_to_preview_rich_text(html)
        self.assertIn('<a href="https://example.com/a?x=1&amp;y=2">Click here</a>', out)
        self.assertNotIn("javascript:", out)
        self.assertNotIn("evil.example", out)
        self.assertNotIn("alert", out)
        self.assertNotIn("<img", out)
        self.assertNotIn("<script", out)
        self.assertIn("bad", out)
        self.assertIn("First<br /><br />", out)
        self.assertIn("A<br />B", out)
        self.assertNotIn("<br /><br /><br /><br />", out)
        self.assertTrue(out.endswith("Last"))

    def test_html_preview_rich_text_caps_blank_lines_at_two_empty_lines(self):
        html = "<p>A</p>" + "<p></p>" * 8 + "<p>B</p>"
        out = gmailer._html_to_preview_rich_text(html)
        self.assertLessEqual(out.count("<br />"), 3)

    def test_get_message_full_returns_sanitized_display_html(self):
        html = base64.urlsafe_b64encode(b"<p>Hi <b>there</b></p>").decode().rstrip("=")
        plain = base64.urlsafe_b64encode(b"Hi there").decode().rstrip("=")
        fake = FakeApi()
        fake.messages["m1"]["payload"] = {
            "headers": [{"name": "Subject", "value": "Hi"}],
            "mimeType": "multipart/alternative",
            "parts": [
                {"mimeType": "text/plain", "body": {"data": plain}},
                {"mimeType": "text/html", "body": {"data": html}},
            ],
        }
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = fake.handler
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)
        msg = gmailer.get_message_full({"client_id": "x"}, "a@example.com", "m1")
        self.assertEqual(msg["displayHtml"], "Hi <b>there</b>")

    def _make_many_unread(self, n=120):
        # Newest first in list_ids; internalDate increases with index number.
        msgs = {}
        ids = []
        for i in range(n, 0, -1):
            mid = f"m{i}"
            ids.append(mid)
            msgs[mid] = {
                "id": mid, "threadId": f"t{i}", "historyId": str(1000 + i), "internalDate": str(1000 + i),
                "snippet": f"snippet {i}", "labelIds": ["INBOX", "UNREAD"],
                "payload": {"headers": [
                    {"name": "From", "value": f"Sender {i} <s{i}@example.com>"},
                    {"name": "Subject", "value": f"Subject {i}"},
                    {"name": "Date", "value": "Sat, 27 Dec 2026 10:00:00 +0000"},
                ]},
            }
        return msgs, ids

    def test_more_than_100_unread_capped_and_mark_all_read_covers_all(self):
        fake = FakeApi()
        fake.messages, fake.list_ids = self._make_many_unread(120)
        fake.profile_history = "2000"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        new_msgs = gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual(new_msgs, [])  # initial seed
        self.assertEqual(len(rt.messages), 100)  # capped
        self.assertEqual(rt.messages[0]["id"], "m120")
        self.assertEqual(rt.messages[-1]["id"], "m21")

        payload = gmailer.build_state_payload({"a@example.com": rt})
        self.assertEqual(payload["totalUnread"], 100)
        self.assertEqual(payload["totalUnreadText"], "100+")
        self.assertTrue(payload["hasMoreUnread"])
        acct_payload = payload["accounts"][0]
        self.assertEqual(acct_payload["unreadCountText"], "100+")
        self.assertTrue(acct_payload["hasMoreUnread"])

        # mark-all-read must cover all matching unread (not just capped 100)
        errors = gmailer.mark_all_read_all_accounts(cfg, {"a@example.com": rt})
        self.assertEqual(errors, {})
        self.assertTrue(fake.batch_modified)
        all_ids = []
        for b in fake.batch_modified:
            self.assertEqual(b["removeLabelIds"], ["UNREAD"])
            all_ids.extend(b["ids"])
        self.assertEqual(len(all_ids), 120)
        self.assertEqual(set(all_ids), {f"m{i}" for i in range(1, 121)})

        # and the standalone notify-click path (limit=None) also covers all
        fake.batch_modified.clear()
        errors2 = gmailer.mark_all_read_for_all_accounts_standalone(cfg)
        self.assertEqual(errors2, {})
        all_ids2 = [i for b in fake.batch_modified for i in b["ids"]]
        self.assertEqual(set(all_ids2), {f"m{i}" for i in range(1, 121)})

    def test_over_100_mark_one_read_pulls_older_no_false_notification(self):
        fake = FakeApi()
        fake.messages, fake.list_ids = self._make_many_unread(120)  # m120 newest ... m1 oldest
        fake.profile_history = "2000"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual(len(rt.messages), 100)
        # watermark should be set to newest seen (m120)
        self.assertEqual(st["accounts"]["a@example.com"].get("lastNotifiedInternalDate"), "1120")

        # Simulate marking m120 read in Gmail: it disappears and m20 becomes the 100th item.
        fake.list_ids = [f"m{i}" for i in range(119, 19, -1)]  # m119..m20
        fake.profile_history = "2001"
        rt.history_id = "2000"  # force history path to detect change
        new_msgs = gmailer.history_sync_account(cfg, st, rt)

        self.assertEqual(len(rt.messages), 100)
        self.assertEqual(rt.messages[0]["id"], "m119")
        self.assertEqual(rt.messages[-1]["id"], "m20")
        # m20 was previously unseen/capped out but is older than watermark -> no notification
        self.assertEqual([m["id"] for m in new_msgs], [])
        # watermark must not move forward past previous max when no newer message exists
        self.assertEqual(st["accounts"]["a@example.com"].get("lastNotifiedInternalDate"), "1120")

    def test_over_100_real_new_email_notifies_and_restart_no_repeat(self):
        fake = FakeApi()
        fake.messages, fake.list_ids = self._make_many_unread(120)  # up to m120
        fake.profile_history = "2000"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        gmailer.full_sync_account(cfg, st, rt)

        # A genuinely new email arrives (newer internalDate than watermark 1120)
        fake.messages["m121"] = {
            "id": "m121", "threadId": "t121", "historyId": "2002", "internalDate": "2005",
            "snippet": "new", "labelIds": ["INBOX", "UNREAD"],
            "payload": {"headers": [
                {"name": "From", "value": "New <new@example.com>"},
                {"name": "Subject", "value": "Really new"},
                {"name": "Date", "value": "now"},
            ]},
        }
        fake.list_ids = ["m121"] + [f"m{i}" for i in range(120, 21, -1)]  # newest + previous 99
        fake.profile_history = "2002"
        rt.history_id = "2000"
        new_msgs = gmailer.history_sync_account(cfg, st, rt)
        self.assertEqual([m["id"] for m in new_msgs], ["m121"])
        self.assertEqual(st["accounts"]["a@example.com"]["lastNotifiedInternalDate"], "2005")

        # Same state after restart must not repeat
        rt2 = gmailer.load_runtime_from_state(st, "a@example.com")
        rt2.history_id = st["accounts"]["a@example.com"]["historyId"]
        fake.profile_history = "2002"
        new_msgs2 = gmailer.full_sync_account(cfg, st, rt2)
        self.assertEqual(new_msgs2, [])

    def test_old_state_file_without_watermark_no_burst(self):
        fake = FakeApi()
        fake.messages, fake.list_ids = self._make_many_unread(120)
        fake.profile_history = "2000"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        # Old state: seeded, known IDs present, but no lastNotifiedInternalDate.
        known = [f"m{i}" for i in range(1, 121)]
        st = {"accounts": {"a@example.com": {"seeded": True, "historyId": "1999", "knownIds": known, "notifiedIds": known[-500:]}}}
        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        # Simulate first poll after upgrade: runtime has no messages loaded.
        new_msgs = gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual(new_msgs, [])  # no burst
        # watermark is recorded for future polls
        self.assertEqual(st["accounts"]["a@example.com"].get("lastNotifiedInternalDate"), "1120")

        # A real new mail after upgrade should notify
        fake.messages["m121"] = {
            "id": "m121", "threadId": "t121", "historyId": "2002", "internalDate": "2005",
            "snippet": "new", "labelIds": ["INBOX", "UNREAD"],
            "payload": {"headers": [
                {"name": "From", "value": "New <new@example.com>"},
                {"name": "Subject", "value": "Really new"},
                {"name": "Date", "value": "now"},
            ]},
        }
        fake.list_ids = ["m121"] + [f"m{i}" for i in range(120, 21, -1)]
        fake.profile_history = "2002"
        new_msgs2 = gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual([m["id"] for m in new_msgs2], ["m121"])

    def test_failed_poll_does_not_advance_watermark(self):
        fake = FakeApi()
        fake.messages, fake.list_ids = self._make_many_unread(120)
        fake.profile_history = "2000"
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False, "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        gmailer.full_sync_account(cfg, st, rt)
        self.assertEqual(st["accounts"]["a@example.com"].get("lastNotifiedInternalDate"), "1120")

        # A new message arrives, but the poll fails (network/API error).
        fake.messages["m121"] = {
            "id": "m121", "threadId": "t121", "historyId": "2002", "internalDate": "2005",
            "snippet": "new", "labelIds": ["INBOX", "UNREAD"],
            "payload": {"headers": [
                {"name": "From", "value": "New <new@example.com>"},
                {"name": "Subject", "value": "Really new"},
                {"name": "Date", "value": "now"},
            ]},
        }
        fake.list_ids = ["m121"] + [f"m{i}" for i in range(120, 21, -1)]
        fake.profile_history = "2002"
        rt.history_id = "2000"

        def failing(method, path, cfg_, email_, params=None, data=None):
            if method == "GET" and path == "/profile":
                raise gmailer.NetworkError("down")
            return fake.handler(method, path, cfg_, email_, params, data)

        gmailer.gmail_get_valid = failing
        # full_sync catches profile errors, so force a real failure on /messages.
        def hard_fail(method, path, cfg_, email_, params=None, data=None):
            if method == "GET" and path == "/messages":
                raise gmailer.NetworkError("down")
            return failing(method, path, cfg_, email_, params, data)

        gmailer.gmail_get_valid = hard_fail
        result = gmailer.sync_one_account(cfg, st, rt)
        self.assertEqual(result, [])
        self.assertEqual(st["accounts"]["a@example.com"].get("lastNotifiedInternalDate"), "1120")
        self.assertEqual(rt.last_internal_date, "1120")

    def test_id_history_capped_at_100(self):
        st = {"accounts": {}}
        for i in range(150):
            gmailer.mark_notified(st, "a@example.com", f"n{i}")
        self.assertEqual(len(st["accounts"]["a@example.com"]["notifiedIds"]), 100)
        self.assertEqual(st["accounts"]["a@example.com"]["notifiedIds"][0], "n50")
        self.assertEqual(st["accounts"]["a@example.com"]["notifiedIds"][-1], "n149")

        rt = gmailer.AccountRuntime("a@example.com")
        rt.known_ids = {f"k{i}" for i in range(150)}
        gmailer.persist_account_runtime(st, rt)
        known = st["accounts"]["a@example.com"]["knownIds"]
        self.assertEqual(len(known), 100)
        self.assertEqual(known, sorted(known))
        self.assertTrue(set(known).issubset({f"k{i}" for i in range(150)}))
        # deterministic across repeated persistence
        gmailer.persist_account_runtime(st, rt)
        self.assertEqual(st["accounts"]["a@example.com"]["knownIds"], known)

    def test_sync_one_account_uses_history_instead_of_full_resync(self):
        fake = FakeApi()
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False,
                                             "historyId": "", "knownIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        calls = []
        def tracking(method, path, cfg_, email_, params=None, data=None):
            calls.append((method, path))
            return fake.handler(method, path, cfg_, email_, params, data)
        gmailer.gmail_get_valid = tracking

        # First poll on a fresh runtime hydrates unread messages once.
        result = gmailer.sync_one_account(cfg, st, rt)
        self.assertEqual(result, [])
        self.assertEqual(len(rt.messages), 2)
        self.assertTrue(rt.messages_loaded)
        self.assertEqual([p for _, p in calls], ["/messages", "/messages/m2", "/messages/m1", "/profile"])

        # Idle poll: should only call /history, never /profile or per-message
        # metadata for the existing unread list.
        calls.clear()
        result = gmailer.sync_one_account(cfg, st, rt)
        self.assertEqual(result, [])
        self.assertEqual([p for _, p in calls], ["/history"])
        self.assertEqual(rt.status, "ok")

    def test_restart_hydrates_unread_without_notification_burst(self):
        fake = FakeApi()
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y", "accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False,
                                             "historyId": "", "knownIds": [], "notifiedIds": []}}}
        rt = gmailer.load_runtime_from_state(st, "a@example.com")
        gmailer.full_sync_account(cfg, st, rt)
        fake.history_calls.clear()

        # Simulate helper restart: state has historyId + knownIds, runtime is fresh.
        rt2 = gmailer.load_runtime_from_state(st, "a@example.com")
        new_msgs = gmailer.sync_one_account(cfg, st, rt2)
        self.assertEqual(new_msgs, [])
        self.assertEqual({m["id"] for m in rt2.messages}, set(fake.list_ids))
        self.assertEqual(rt2.status, "ok")

    def test_startup_notify_enabled_defaults_true_and_respects_setting(self):
        orig = gmailer.load_ui_settings
        gmailer.load_ui_settings = lambda: {}
        self.addCleanup(setattr, gmailer, "load_ui_settings", orig)
        self.assertTrue(gmailer.startup_notify_enabled())
        gmailer.load_ui_settings = lambda: {"notifyOnStartupUnread": False}
        self.assertFalse(gmailer.startup_notify_enabled())
        gmailer.load_ui_settings = lambda: {"notifyOnStartupUnread": "off"}
        self.assertFalse(gmailer.startup_notify_enabled())

    def test_codes_from_full_message(self):
        self.assertEqual(gmailer.codes_from_full_message(None), [])
        self.assertEqual(gmailer.codes_from_full_message({"subject": "Code 123456"}), ["123456"])

    def test_codes_and_full_message_returns_both(self):
        fake = FakeApi()
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = lambda method, path, cfg, email, params=None, data=None: fake.handler(method, path, cfg, email, params, data)
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig)

        cfg = {"client_id": "x", "client_secret": "y"}
        codes, full = gmailer.codes_and_full_message(cfg, "a@example.com", "m1")
        self.assertEqual(codes, ["123456"])
        self.assertEqual(full["id"], "m1")
        self.assertEqual(full["subject"], "Your verification code")


if __name__ == "__main__":
    unittest.main()
