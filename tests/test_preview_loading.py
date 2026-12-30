"""Regression tests for preview body loading responsiveness and lost commands."""

import importlib.util
import json
import os
import select
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "gmailer.py"
spec = importlib.util.spec_from_file_location("gmailer", MODULE_PATH)
gmailer = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(gmailer)


def make_fake_api(ids, delay=0.0, on_full=None):
    """Simple fake Gmail API with optional latency and full-message hook."""
    calls = []

    def handler(method, path, cfg, email, params=None, data=None):
        params = params or {}
        calls.append((method, path, params.get("format", "")))
        if delay:
            time.sleep(delay)
        if path == "/history":
            return {"historyId": "10", "history": []}
        if path == "/profile":
            return {"historyId": "10"}
        if path == "/messages":
            return {"messages": [{"id": mid} for mid in ids]}
        if path.startswith("/messages/m"):
            mid = path.split("/")[-1]
            if params.get("format") == "full" and on_full is not None:
                extra = on_full(mid, params)
                if extra is not None:
                    return extra
            return {
                "id": mid, "threadId": "t", "historyId": "10",
                "internalDate": "1000", "snippet": "snippet " + mid,
                "labelIds": ["UNREAD"],
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Sender <s@example.com>"},
                        {"name": "Subject", "value": "Subject " + mid},
                        {"name": "Date", "value": "Sat, 27 Dec 2026 10:00:00 +0000"},
                    ],
                    "mimeType": "text/plain",
                    "body": {"data": gmailer.b64url(("Full body " + mid).encode())},
                },
            }
        raise AssertionError((method, path, params, data))

    return handler, calls


class DaemonHarness:
    """Runs gmailer.daemon_loop over pipes with injected fake API."""

    def __init__(self, test, handler, messages, history_id="10", notify_startup=False):
        self.test = test
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        gmailer.SENSITIVE_DIR = root / ".ssh" / "omarchy" / "gmailer"
        gmailer.STATE_DIR = root / ".local" / "state" / "omarchy" / "gmailer"
        gmailer.CONFIG_PATH = gmailer.SENSITIVE_DIR / "config.json"
        gmailer.TOKENS_DIR = gmailer.SENSITIVE_DIR / "tokens"
        gmailer.STATE_PATH = gmailer.STATE_DIR / "state.json"
        gmailer.ensure_app_dir()
        gmailer.CONFIG_PATH.write_text(json.dumps({"accounts": [{"email": "a@example.com"}]}))
        (gmailer.STATE_DIR / "plugin-settings.json").write_text(
            json.dumps({"notifyOnStartupUnread": notify_startup})
        )
        gmailer.save_state({"accounts": {"a@example.com": {
            "seeded": True, "historyId": history_id,
            "knownIds": [m["id"] for m in messages],
        }}})
        self.messages = messages
        self.orig_gv = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = handler
        self.orig_stdin, self.orig_stdout = sys.stdin, sys.stdout
        self.in_r, self.in_w = os.pipe()
        self.out_r, self.out_w = os.pipe()
        self.stdin_file = os.fdopen(self.in_r, "r", encoding="utf-8")
        self.stdout_file = os.fdopen(self.out_w, "w", encoding="utf-8")
        sys.stdin, sys.stdout = self.stdin_file, self.stdout_file
        self.buf = b""
        self.thread = threading.Thread(target=gmailer.daemon_loop, daemon=True)
        self.thread.start()

    def close(self):
        try:
            os.write(self.in_w, b'{"cmd":"shutdown"}\n')
        except OSError:
            pass
        try:
            os.close(self.in_w)
        except OSError:
            pass
        self.thread.join(timeout=3)
        sys.stdin, sys.stdout = self.orig_stdin, self.orig_stdout
        for f in (self.stdin_file, self.stdout_file):
            try:
                f.close()
            except OSError:
                pass
        try:
            os.close(self.out_r)
        except OSError:
            pass
        gmailer.gmail_get_valid = self.orig_gv

    def read_event(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buf:
            rem = deadline - time.monotonic()
            self.test.assertGreater(rem, 0, "timed out waiting for helper event")
            ready, _, _ = select.select([self.out_r], [], [], rem)
            self.test.assertTrue(ready, "timed out waiting for helper event")
            self.buf += os.read(self.out_r, 65536)
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line)

    def wait_for_events(self, pred, timeout=3.0, ignore=()):
        """Return events until pred(event) is true; raises on timeout."""
        deadline = time.monotonic() + timeout
        found = []
        while time.monotonic() < deadline:
            ev = self.read_event(timeout=max(0.05, deadline - time.monotonic()))
            if ev.get("type") in ignore:
                continue
            found.append(ev)
            if pred(ev):
                return found
        self.test.fail("timed out waiting for event; saw " + repr(found))


class PreviewLoadingTests(unittest.TestCase):
    def setUp(self):
        self.orig_paths = (
            gmailer.SENSITIVE_DIR, gmailer.STATE_DIR, gmailer.CONFIG_PATH,
            gmailer.TOKENS_DIR, gmailer.STATE_PATH, gmailer.gmail_get_valid,
            sys.stdin, sys.stdout,
        )

    def tearDown(self):
        (gmailer.SENSITIVE_DIR, gmailer.STATE_DIR, gmailer.CONFIG_PATH,
         gmailer.TOKENS_DIR, gmailer.STATE_PATH, gmailer.gmail_get_valid,
         sys.stdin, sys.stdout) = self.orig_paths

    def test_burst_of_preview_requests_all_get_responses(self):
        # Regression: select() + sys.stdin.readline() left extra lines from a
        # single pipe write buffered inside Python, so their requests hung
        # forever while QML kept showing "Loading message…".
        ids = ["m1", "m2", "m3"]
        messages = [{"id": mid} for mid in ids]
        handler, _ = make_fake_api(ids)
        h = DaemonHarness(self, handler, messages)
        try:
            h.wait_for_events(lambda e: e["type"] == "state")

            reqs = [
                {"cmd": "get_message_body", "account": "a@example.com", "id": mid, "requestId": "r" + str(i)}
                for i, mid in enumerate(ids)
            ]
            os.write(h.in_w, ("\n".join(json.dumps(r) for r in reqs) + "\n").encode())
            responses = []
            deadline = time.monotonic() + 3.0
            while len(responses) < len(ids) and time.monotonic() < deadline:
                ev = h.read_event(timeout=max(0.05, deadline - time.monotonic()))
                if ev.get("type") == "message_body":
                    responses.append(ev)
            self.assertEqual([r["requestId"] for r in responses], ["r0", "r1", "r2"])
            self.assertEqual([r["bodyText"] for r in responses],
                             ["Full body m1", "Full body m2", "Full body m3"])
        finally:
            h.close()

    def test_split_line_and_burst_in_same_write(self):
        ids = ["m1", "m2"]
        handler, _ = make_fake_api(ids)
        h = DaemonHarness(self, handler, [{"id": mid} for mid in ids])
        try:
            h.wait_for_events(lambda e: e["type"] == "state")
            r1 = json.dumps({"cmd": "get_message_body", "account": "a@example.com", "id": "m1", "requestId": "a"})
            r2 = json.dumps({"cmd": "get_message_body", "account": "a@example.com", "id": "m2", "requestId": "b"})
            os.write(h.in_w, r1[:12].encode())
            time.sleep(0.05)
            os.write(h.in_w, (r1[12:] + "\n" + r2 + "\n").encode())
            responses = []
            deadline = time.monotonic() + 3.0
            while len(responses) < 2 and time.monotonic() < deadline:
                ev = h.read_event(timeout=max(0.05, deadline - time.monotonic()))
                if ev.get("type") == "message_body":
                    responses.append(ev)
            self.assertEqual([r["requestId"] for r in responses], ["a", "b"])
        finally:
            h.close()

    def test_startup_notifications_do_not_block_preview_requests(self):
        # Startup notifications fetch full bodies before emitting new_mail.
        # A slow one must not stall get_message_body in the command loop.
        ids = ["m1", "m2"]
        release = threading.Event()
        started = threading.Event()

        def on_full(mid, params):
            if mid == "m1":
                started.set()
                release.wait(timeout=5)
            return None

        handler, _ = make_fake_api(ids, on_full=on_full)
        h = DaemonHarness(self, handler, [{"id": mid} for mid in ids], notify_startup=True)
        try:
            h.wait_for_events(lambda e: e["type"] == "state")
            self.assertTrue(started.wait(timeout=2), "startup notification never started")
            # m1 startup body fetch is blocked; preview of m2 must still load.
            os.write(h.in_w, (json.dumps({
                "cmd": "get_message_body", "account": "a@example.com", "id": "m2", "requestId": "p2"
            }) + "\n").encode())
            evs = h.wait_for_events(lambda e: e.get("type") == "message_body", timeout=3.0,
                                    ignore=("new_mail",))
            self.assertEqual(evs[-1]["requestId"], "p2")
            self.assertEqual(evs[-1]["bodyText"], "Full body m2")
        finally:
            release.set()
            h.close()

    def test_hydration_fetches_metadata_concurrently(self):
        ids = [f"m{i}" for i in range(1, 25)]
        active = [0]
        peak = [0]
        lock = threading.Lock()

        def handler(method, path, cfg, email, params=None, data=None):
            params = params or {}
            if path == "/profile":
                return {"historyId": "10"}
            if path == "/messages":
                return {"messages": [{"id": mid} for mid in ids]}
            if path.startswith("/messages/m") and params.get("format") == "metadata":
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                try:
                    time.sleep(0.15)
                    mid = path.split("/")[-1]
                    return {
                        "id": mid, "threadId": "t", "historyId": "10", "internalDate": "1000",
                        "snippet": "s", "labelIds": ["UNREAD"],
                        "payload": {"headers": [
                            {"name": "From", "value": "S <s@example.com>"},
                            {"name": "Subject", "value": "Sub"},
                        ]},
                    }
                finally:
                    with lock:
                        active[0] -= 1
            raise AssertionError((method, path, params))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        gmailer.SENSITIVE_DIR = Path(tmp.name) / ".ssh" / "omarchy" / "gmailer"
        gmailer.STATE_DIR = Path(tmp.name) / ".local" / "state" / "omarchy" / "gmailer"
        gmailer.CONFIG_PATH = gmailer.SENSITIVE_DIR / "config.json"
        gmailer.TOKENS_DIR = gmailer.SENSITIVE_DIR / "tokens"
        gmailer.STATE_PATH = gmailer.STATE_DIR / "state.json"
        gmailer.ensure_app_dir()

        cfg = {"accounts": [{"email": "a@example.com"}]}
        st = {"accounts": {"a@example.com": {"needs_initial_seed": True, "seeded": False,
                                             "historyId": "", "knownIds": []}}}
        rt = gmailer.AccountRuntime("a@example.com")
        orig = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = handler
        try:
            t0 = time.monotonic()
            new_msgs = gmailer.full_sync_account(cfg, st, rt)
            elapsed = time.monotonic() - t0
        finally:
            gmailer.gmail_get_valid = orig
        self.assertEqual(new_msgs, [])
        self.assertEqual([m["id"] for m in rt.messages], ids)
        self.assertGreaterEqual(peak[0], 2, "metadata fetches should overlap")
        self.assertLess(elapsed, 24 * 0.15 * 0.6, "hydration should be faster than sequential")


    def test_slow_poll_does_not_stall_preview_requests(self):
        # A poll that takes longer than POLL_INTERVAL must not block commands.
        ids = ["m1"]
        base, _ = make_fake_api(ids)
        poll_started = threading.Event()
        release_first = threading.Event()
        first = [True]

        def handler(method, path, cfg, email, params=None, data=None):
            if path == "/messages" and first[0]:
                first[0] = False
                poll_started.set()
                release_first.wait(timeout=5)
            return base(method, path, cfg, email, params, data)

        h = DaemonHarness(self, handler, [{"id": "m1"}])
        try:
            h.wait_for_events(lambda e: e["type"] == "state")
            self.assertTrue(poll_started.wait(timeout=2), "initial poll never started")
            t0 = time.monotonic()
            os.write(h.in_w, (json.dumps({
                "cmd": "get_message_body", "account": "a@example.com",
                "id": "m1", "requestId": "p1",
            }) + "\n").encode())
            evs = h.wait_for_events(lambda e: e.get("type") == "message_body", timeout=3.0)
            self.assertLess(time.monotonic() - t0, 1.5, "preview was blocked by slow poll")
            self.assertEqual(evs[-1]["bodyText"], "Full body m1")
        finally:
            release_first.set()
            h.close()

    def test_refetch_cancels_old_poll_and_ignores_stale_results(self):
        ids = ["m1"]
        base, _ = make_fake_api(ids)
        poll_started = threading.Event()
        release_first = threading.Event()
        list_calls = [0]

        def handler(method, path, cfg, email, params=None, data=None):
            if path == "/messages":
                list_calls[0] += 1
                if list_calls[0] == 1:
                    poll_started.set()
                    release_first.wait(timeout=5)
            return base(method, path, cfg, email, params, data)

        h = DaemonHarness(self, handler, [{"id": "m1"}])
        try:
            h.wait_for_events(lambda e: e["type"] == "state")
            self.assertTrue(poll_started.wait(timeout=2), "initial poll never started")
            os.write(h.in_w, b'{"cmd":"refetch"}\n')
            h.wait_for_events(
                lambda e: e["type"] == "state" and len((e.get("accounts") or [{}])[0].get("messages", [])) > 0,
                timeout=3.0,
            )
            # Refetch must have started a second poll while the first is still in flight.
            self.assertEqual(list_calls[0], 2)
            release_first.set()
            # Stale generation must not emit any final state.
            time.sleep(0.25)
            extra = []
            while select.select([h.out_r], [], [], 0.05)[0]:
                h.buf += os.read(h.out_r, 65536)
            while b"\n" in h.buf:
                line, h.buf = h.buf.split(b"\n", 1)
                extra.append(json.loads(line))
            self.assertEqual([e for e in extra if e.get("type") == "state"], [])
        finally:
            release_first.set()
            h.close()

    def test_startup_notify_click_action_opens_without_marking_read(self):
        ids = ["m1"]
        base, _ = make_fake_api(ids)
        h = DaemonHarness(self, base, [{"id": "m1"}], notify_startup=True)
        try:
            evs = h.wait_for_events(lambda e: e.get("type") == "new_mail", timeout=3.0)
            self.assertEqual(evs[-1]["message"]["clickAction"], "open")
        finally:
            h.close()

    def test_cancel_all_fetches_aborts_slow_http_request(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class SlowHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(6)
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        gen, cancel = gmailer._begin_fetch()
        outcome = []

        def run():
            try:
                with gmailer._fetch_scope(cancel):
                    gmailer.http_json("GET", f"http://127.0.0.1:{server.server_port}/slow", timeout=20)
                outcome.append("ok")
            except gmailer.FetchCancelled:
                outcome.append("cancelled")
            except Exception as e:
                outcome.append(type(e).__name__)
            finally:
                gmailer._end_fetch(gen)

        t = threading.Thread(target=run, daemon=True)
        t0 = time.monotonic()
        t.start()
        time.sleep(0.2)
        self.assertEqual(gmailer.cancel_all_fetches(), 1)
        t.join(timeout=4)
        self.assertFalse(t.is_alive(), "cancelled HTTP request did not abort promptly")
        self.assertEqual(outcome, ["cancelled"])
        self.assertLess(time.monotonic() - t0, 4.0)


if __name__ == "__main__":
    unittest.main()
