"""Tests for opt-in body image loading."""

import base64
import importlib.util
import json
import os
import select
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "gmailer.py"
spec = importlib.util.spec_from_file_location("gmailer_images", MODULE_PATH)
gmailer = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(gmailer)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_gmailer import FakeApi  # reuse fake Gmail API


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)


def png_bytes(w: int = 8, h: int = 6, padding: int = 0) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", b"x" * padding) + _chunk(b"IEND", b"")


def gif_bytes(w: int = 8, h: int = 6) -> bytes:
    return b"GIF89a" + struct.pack("<HHBBB", w, h, 0x80, 0, 0)


def jpeg_bytes(w: int = 8, h: int = 6) -> bytes:
    sof = struct.pack(">BHHB", 8, h, w, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    return b"\xff\xd8\xff\xe0" + struct.pack(">H", 4) + b"JFIF" + b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof + b"\xff\xd9"


def webp_vp8x_bytes(w: int = 8, h: int = 6) -> bytes:
    payload = b"\x00" * 4 + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8X" + struct.pack("<I", len(payload)) + payload


def html_payload(html: str, extra_parts: list[dict] | None = None) -> dict:
    return {
        "mimeType": "multipart/mixed",
        "parts": [{"mimeType": "text/html", "body": {"data": b64(html.encode("utf-8"))}}] + (extra_parts or []),
    }


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    def getheader(self, name, default=None):
        return next((v for k, v in self.headers.items() if k.lower() == name.lower()), default)

    def read(self, n=None):
        if n is None:
            out, self._body = self._body, b""
            return out
        out, self._body = self._body[:n], self._body[n:]
        return out


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        gmailer.STATE_DIR = Path(self.tmp.name) / ".local" / "state" / "omarchy" / "gmailer"
        gmailer.STATE_PATH = gmailer.STATE_DIR / "state.json"
        gmailer.ensure_app_dir()

    def _cache_file(self, name="abc123.png"):
        return (gmailer.image_cache_dir() / name).as_uri()

    def test_blocked_by_default_no_requests_and_no_img(self):
        calls = []

        def no_fetch(url):
            calls.append(url)
            raise AssertionError("image fetched before opt-in")

        orig = gmailer._fetch_https_image
        gmailer._fetch_https_image = no_fetch
        self.addCleanup(setattr, gmailer, "_fetch_https_image", orig)

        payload = html_payload(
            '<p>Hi <img src="https://cdn.example.com/a.png" alt="Remote">'
            ' <img src="cid:logo@example" alt="Logo"></p>',
            [{"mimeType": "image/png", "headers": [{"name": "Content-ID", "value": "<logo@example>"}],
              "body": {"data": b64(png_bytes())}}],
        )
        fake = FakeApi()
        fake.messages["m1"]["payload"] = payload
        orig_gv = gmailer.gmail_get_valid
        gmailer.gmail_get_valid = fake.handler
        self.addCleanup(setattr, gmailer, "gmail_get_valid", orig_gv)

        msg = gmailer.get_message_full({}, "a@example.com", "m1")
        self.assertTrue(msg["hasImages"])
        self.assertNotIn("<img", msg["displayHtml"])
        self.assertNotIn("cdn.example.com", msg["displayHtml"])
        self.assertNotIn("cid:", msg["displayHtml"])
        self.assertEqual(calls, [])
        self.assertFalse(gmailer.image_cache_dir().exists())

        no_image = html_payload("<p>Just <b>text</b></p>")
        self.assertFalse(gmailer.message_has_images(no_image))
        self.assertEqual(gmailer.extract_preview_html(no_image), "Just <b>text</b>")

    def test_python_sanitizer_allows_only_local_cache_img_with_dims(self):
        good = self._cache_file("deadbeef.png")
        bad_srcs = [
            "https://cdn.example/a.png",
            "http://cdn.example/a.png",
            "data:image/png;base64,iVBORw0KGgo=",
            "javascript:alert(1)",
            "/etc/passwd",
            "file:///etc/passwd",
            (gmailer.image_cache_dir() / "../outside.png").as_uri(),
        ]
        sources = {good: {"src": good, "width": 300, "height": 200}}
        for src in bad_srcs:
            sources[src] = {"src": src, "width": 300, "height": 200}
        sources["https://cdn.example/failed.png"] = {"src": "https://cdn.example/failed.png", "width": 10, "height": 10}
        sources[good.replace(".png", ".svg")] = {"src": good.replace(".png", ".svg"), "width": 10, "height": 10}

        html = (
            '<p><img src="' + good + '" width="999" height="999" /></p>'
            + "".join('<img src="' + s + '" alt="bad" />' for s in bad_srcs)
            + '<img src="https://cdn.example/failed.png" alt="Broken &amp; <b>alt</b>">'
            + '<img src="' + good.replace(".png", ".svg") + '" alt="svg">'
        )
        out = gmailer._html_to_preview_rich_text(html, image_sources=sources)
        self.assertEqual(out.count("<img"), 1)
        self.assertIn('<img src="' + good + '" width="300" height="200" />', out)
        for marker in ("cdn.example", "data:", "javascript:", "/etc/passwd", "outside.png", ".svg", "onerror"):
            self.assertNotIn(marker, out)
        self.assertIn("Broken &amp; &lt;b&gt;alt&lt;/b&gt;", out)
        # Blocked mode (default) emits no <img> and no alt text.
        self.assertNotIn("<img", gmailer._html_to_preview_rich_text(html))

    def test_private_loopback_link_local_and_local_hosts_refused(self):
        blocked = [
            "http://example.com/a.png",
            "https://127.0.0.1/a.png",
            "https://10.0.0.1/a.png",
            "https://192.168.1.1/a.png",
            "https://172.16.0.1/a.png",
            "https://169.254.169.254/a.png",
            "https://100.64.0.1/a.png",
            "https://[::1]/a.png",
            "https://[fc00::1]/a.png",
            "https://[fe80::1]/a.png",
            "https://[::ffff:127.0.0.1]/a.png",
            "https://localhost/a.png",
            "https://printer.local/a.png",
            "https://user:pass@example.com/a.png",
            "https://example.com:8443/a.png",
        ]
        for url in blocked:
            with self.subTest(url=url), self.assertRaises(ValueError):
                gmailer._validate_image_url(url)

        # Every resolved IP is checked, not just the first.
        orig = socket.getaddrinfo

        def fake_getaddrinfo(host, port, **kwargs):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0)),
            ]

        socket.getaddrinfo = fake_getaddrinfo
        self.addCleanup(setattr, socket, "getaddrinfo", orig)
        with self.assertRaises(ValueError):
            gmailer._validate_image_url("https://cdn.example/a.png")

    def test_connects_to_checked_ip_with_original_host(self):
        orig_dns = socket.getaddrinfo
        orig_conn = socket.create_connection

        def fake_getaddrinfo(host, port, **kwargs):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:2800:220:1:248:1893:25c8:1946", 0)),
            ]

        connected = []

        def fake_connect(address, timeout, source_address=None):
            connected.append(address)
            raise RuntimeError("stop after connect")

        socket.getaddrinfo = fake_getaddrinfo
        socket.create_connection = fake_connect
        self.addCleanup(setattr, socket, "getaddrinfo", orig_dns)
        self.addCleanup(setattr, socket, "create_connection", orig_conn)

        host, port, ips = gmailer._validate_image_url("https://cdn.example/a.png")
        self.assertEqual(ips, ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"])
        conn = gmailer._PinnedHTTPSConnection(host, port, ips[0], 1)
        with self.assertRaises(RuntimeError):
            conn.connect()
        self.assertEqual(connected, [("93.184.216.34", 443)])
        self.assertEqual(conn.host, "cdn.example")

    def test_redirects_revalidated_and_no_cookies_or_referrer(self):
        calls = []

        class FakeConn:
            def __init__(self, host, port, pinned_ip, timeout):
                self.host = host
                self.pinned_ip = pinned_ip
                self.requests = []
                self.sock = None

            def request(self, method, path, headers=None):
                self.requests.append((self.host, path, headers or {}))
                calls.append((self.host, self.pinned_ip, headers or {}))

            def getresponse(self):
                step = len(calls)
                if step == 1:
                    return FakeResponse(302, headers={"Location": "https://other.example/final.png"})
                return FakeResponse(200, png_bytes())

            def close(self):
                pass

        orig_conn = gmailer._PinnedHTTPSConnection
        orig_dns = socket.getaddrinfo
        gmailer._PinnedHTTPSConnection = FakeConn

        def fake_getaddrinfo(host, port, **kwargs):
            if "loop" in host:
                addr = "127.0.0.1"
            elif "local" in host:
                addr = "10.1.2.3"
            else:
                addr = "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, 0))]

        socket.getaddrinfo = fake_getaddrinfo
        self.addCleanup(setattr, gmailer, "_PinnedHTTPSConnection", orig_conn)
        self.addCleanup(setattr, socket, "getaddrinfo", orig_dns)

        data = gmailer._fetch_https_image("https://cdn.example/start.png")
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual([c[0] for c in calls], ["cdn.example", "other.example"])
        for _, _, headers in calls:
            self.assertNotIn("Cookie", headers)
            self.assertNotIn("Referer", headers)

        # Redirect targets are fully re-validated.
        for target in ("https://loop.example/x.png", "https://printer.local/x.png", "http://cdn.example/x.png"):
            calls.clear()
            target_holder = {"target": target}

            class RedirectConn(FakeConn):
                def getresponse(self):
                    if len(calls) == 1:
                        return FakeResponse(302, headers={"Location": target_holder["target"]})
                    return FakeResponse(200, png_bytes())

            gmailer._PinnedHTTPSConnection = RedirectConn
            with self.subTest(target=target), self.assertRaises(ValueError):
                gmailer._fetch_https_image("https://cdn.example/start.png")
            self.assertEqual(len(calls), 1)
            gmailer._PinnedHTTPSConnection = FakeConn

    def test_too_many_redirects(self):
        calls = []

        class LoopConn:
            def __init__(self, host, port, pinned_ip, timeout):
                self.host, self.sock = host, None

            def request(self, method, path, headers=None):
                calls.append(path)

            def getresponse(self):
                return FakeResponse(302, headers={"Location": "https://cdn.example/loop"})

            def close(self):
                pass

        orig_conn = gmailer._PinnedHTTPSConnection
        orig_dns = socket.getaddrinfo
        gmailer._PinnedHTTPSConnection = LoopConn
        socket.getaddrinfo = lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        self.addCleanup(setattr, gmailer, "_PinnedHTTPSConnection", orig_conn)
        self.addCleanup(setattr, socket, "getaddrinfo", orig_dns)
        with self.assertRaisesRegex(ValueError, "too many redirects"):
            gmailer._fetch_https_image("https://cdn.example/loop")
        self.assertEqual(len(calls), gmailer.IMAGE_MAX_REDIRECTS + 1)

    def test_image_types_checked_by_content(self):
        good = [
            (png_bytes(), "png", (8, 6)),
            (gif_bytes(), "gif", (8, 6)),
            (jpeg_bytes(), "jpg", (8, 6)),
            (webp_vp8x_bytes(), "webp", (8, 6)),
        ]
        for data, ext, dims in good:
            with self.subTest(ext=ext):
                self.assertEqual(gmailer._image_format_and_size(data), (ext, dims[0], dims[1]))
        bad = [
            b"<html><script>alert(1)</script></html>",
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 4,
            b"\xff\xd8\xff" + b"not a jpeg",
            b"RIFF\x00\x00\x00\x00WEBP" + b"XXXX" + b"\x00" * 20,
            png_bytes(4001, 10),
            png_bytes(10, 4001),
            png_bytes(0, 10),
            b"",
        ]
        for data in bad:
            with self.subTest(bad=data[:12]):
                self.assertIsNone(gmailer._image_format_and_size(data))

        # A fake image ending in .png shows alt text and emits no <img>.
        orig = gmailer._fetch_https_image
        gmailer._fetch_https_image = lambda url: b"<html>fake png</html>"
        self.addCleanup(setattr, gmailer, "_fetch_https_image", orig)
        payload = html_payload('<p><img src="https://cdn.example/fake.png" alt="Not an image"></p>')
        out = gmailer.build_loaded_image_html(payload)
        self.assertNotIn("<img", out)
        self.assertNotIn("cdn.example", out)
        self.assertIn("Not an image", out)

    def test_size_dimension_and_count_limits(self):
        # 2 MB per image (declared Content-Length also refused early).
        self.assertIsNone(gmailer._image_format_and_size(b"\x89PNG\r\n\x1a\n" + b"x" * gmailer.IMAGE_MAX_BYTES))
        oversized = png_bytes(padding=gmailer.IMAGE_MAX_BYTES)
        orig = gmailer._fetch_https_image
        gmailer._fetch_https_image = lambda url: oversized
        self.addCleanup(setattr, gmailer, "_fetch_https_image", orig)
        payload = html_payload('<img src="https://cdn.example/big.png" alt="Huge">')
        out = gmailer.build_loaded_image_html(payload)
        self.assertNotIn("<img", out)
        self.assertIn("Huge", out)

        # Content-Length over the limit is rejected without reading the body.
        class DeclaredConn:
            def __init__(self, host, port, pinned_ip, timeout):
                self.sock = None

            def request(self, *a, **kw):
                pass

            def getresponse(self):
                return FakeResponse(200, b"", headers={"Content-Length": str(gmailer.IMAGE_MAX_BYTES + 1)})

            def close(self):
                pass

        orig_conn = gmailer._PinnedHTTPSConnection
        orig_dns = socket.getaddrinfo
        gmailer._PinnedHTTPSConnection = DeclaredConn
        socket.getaddrinfo = lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        self.addCleanup(setattr, gmailer, "_PinnedHTTPSConnection", orig_conn)
        self.addCleanup(setattr, socket, "getaddrinfo", orig_dns)
        gmailer._fetch_https_image = orig
        with self.assertRaisesRegex(ValueError, "too large"):
            gmailer._fetch_https_image("https://cdn.example/big.png")

    def test_count_and_total_limits_and_cache_permissions_cleanup(self):
        small = png_bytes()
        orig = gmailer._fetch_https_image
        gmailer._fetch_https_image = lambda url: small
        self.addCleanup(setattr, gmailer, "_fetch_https_image", orig)

        # 30 images -> capped at 24; extras show alt text.
        html = "".join(f'<img src="https://cdn.example/{i}.png" alt="Extra{i}">' for i in range(30))
        out = gmailer.build_loaded_image_html(html_payload(html))
        self.assertEqual(out.count("<img"), gmailer.IMAGE_MAX_COUNT)
        self.assertIn("Extra24", out)
        self.assertNotIn("Extra23", out)

        files = list(gmailer.image_cache_dir().iterdir())
        self.assertTrue(files)
        for f in files:
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)
        self.assertEqual(gmailer.image_cache_dir().stat().st_mode & 0o777, 0o700)

        # 10 MB per message cap: 6 x ~1.9 MB images -> only 5 fit.
        big = png_bytes(padding=1_900_000)
        self.assertLess(gmailer._image_format_and_size(big)[1], gmailer.IMAGE_MAX_BYTES)
        gmailer._fetch_https_image = lambda url: big
        html = "".join(f'<img src="https://cdn.example/big{i}.png" alt="Big{i}">' for i in range(6))
        out = gmailer.build_loaded_image_html(html_payload(html))
        self.assertEqual(out.count("<img"), 5)
        self.assertIn("Big5", out)

        # 4000 px per side is the boundary.
        gmailer._fetch_https_image = lambda url: png_bytes(4000, 4000)
        out = gmailer.build_loaded_image_html(html_payload('<img src="https://cdn.example/max.png" alt="Max">'))
        self.assertEqual(out.count("<img"), 1)
        self.assertIn('width="480" height="480"', out)
        gmailer._fetch_https_image = lambda url: png_bytes(4001, 1)
        out = gmailer.build_loaded_image_html(html_payload('<img src="https://cdn.example/too-wide.png" alt="Max">'))
        self.assertNotIn("<img", out)
        self.assertIn("Max", out)

        # Old cache files are cleaned up; fresh ones stay.
        old = gmailer.image_cache_dir() / "olddeadbeef.png"
        old.write_bytes(small)
        os.chmod(old, 0o600)
        old_time = time.time() - 2 * 86400
        os.utime(old, (old_time, old_time))
        fresh = sorted(gmailer.image_cache_dir().glob("*.png"))[0]
        gmailer._cleanup_image_cache()
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_timeout_and_failed_fetch_show_alt_text(self):
        class TimeoutConn:
            def __init__(self, host, port, pinned_ip, timeout):
                self.sock = None

            def request(self, *a, **kw):
                raise socket.timeout("timed out")

            def close(self):
                pass

        orig_conn = gmailer._PinnedHTTPSConnection
        orig_dns = socket.getaddrinfo
        gmailer._PinnedHTTPSConnection = TimeoutConn
        socket.getaddrinfo = lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        self.addCleanup(setattr, gmailer, "_PinnedHTTPSConnection", orig_conn)
        self.addCleanup(setattr, socket, "getaddrinfo", orig_dns)
        payload = html_payload('<img src="https://cdn.example/slow.png" alt="Slow image">')
        out = gmailer.build_loaded_image_html(payload)
        self.assertNotIn("<img", out)
        self.assertIn("Slow image", out)
        self.assertNotIn("cdn.example", out)

    def test_cid_inline_image_loads_locally(self):
        png = png_bytes(100, 50)
        payload = html_payload(
            '<p>Before <img src="cid:logo@example" alt="Logo"> after</p>',
            [{"mimeType": "image/png", "headers": [{"name": "Content-ID", "value": "<logo@example>"}],
              "body": {"data": b64(png)}}],
        )
        out = gmailer.build_loaded_image_html(payload, email="a@example.com", msg_id="m1")
        self.assertEqual(out.count("<img"), 1)
        self.assertIn('width="100" height="50"', out)
        self.assertNotIn("cid:", out)
        self.assertNotIn("https://", out)
        self.assertIn("file://", out)
        src = out.split('src="', 1)[1].split('"', 1)[0]
        self.assertTrue(src.startswith(gmailer.image_cache_dir().as_uri() + "/"))
        self.assertTrue(Path(src.replace("file://", "")).read_bytes().startswith(png))

    def test_daemon_protocol_blocked_until_load_images(self):
        fetched = []

        def fake_fetch(url):
            fetched.append(url)
            return png_bytes(800, 600)

        orig_fetch = gmailer._fetch_https_image
        orig_gv = gmailer.gmail_get_valid
        orig_config = gmailer.CONFIG_PATH
        orig_stdin, orig_stdout = sys.stdin, sys.stdout
        gmailer.CONFIG_PATH = Path(self.tmp.name) / ".ssh" / "omarchy" / "gmailer" / "config.json"
        gmailer.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        gmailer.CONFIG_PATH.write_text(json.dumps({"accounts": [{"email": "a@example.com"}]}), encoding="utf-8")
        gmailer._fetch_https_image = fake_fetch

        fake = FakeApi()
        fake.messages["m1"]["payload"] = html_payload('<p>Hi <img src="https://cdn.example/a.png" alt="Pic"></p>')
        gmailer.gmail_get_valid = fake.handler

        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        stdin_file = os.fdopen(in_r, "r", encoding="utf-8")
        stdout_file = os.fdopen(out_w, "w", encoding="utf-8")
        sys.stdin, sys.stdout = stdin_file, stdout_file
        out_buf = b""

        def read_event(timeout=5.0):
            nonlocal out_buf
            deadline = time.monotonic() + timeout
            while b"\n" not in out_buf:
                remaining = deadline - time.monotonic()
                self.assertGreater(remaining, 0, "timed out waiting for helper event")
                ready, _, _ = select.select([out_r], [], [], remaining)
                self.assertTrue(ready, "timed out waiting for helper event")
                out_buf += os.read(out_r, 65536)
            line, out_buf = out_buf.split(b"\n", 1)
            return json.loads(line.decode("utf-8"))

        thread = threading.Thread(target=gmailer.daemon_loop, daemon=True)
        thread.start()
        try:
            # Drain initial ready/state events (the first poll may emit another state).
            seen = set()
            while not {"ready", "state"}.issubset(seen):
                seen.add(read_event()["type"])

            os.write(in_w, (json.dumps({"cmd": "get_message_body", "account": "a@example.com", "id": "m1", "requestId": "r1"}) + "\n").encode())
            while True:
                ev = read_event()
                if ev.get("type") == "message_body":
                    break
            self.assertTrue(ev["hasImages"])
            self.assertNotIn("<img", ev["bodyHtml"])
            self.assertNotIn("cdn.example", ev["bodyHtml"])
            self.assertEqual(fetched, [])

            os.write(in_w, (json.dumps({"cmd": "load_images", "account": "a@example.com", "id": "m1", "requestId": "r2", "maxWidth": 400}) + "\n").encode())
            while True:
                ev = read_event()
                if ev.get("type") == "message_images":
                    break
            self.assertIn('<img src="file://', ev["bodyHtml"])
            self.assertNotIn("https://", ev["bodyHtml"])
            self.assertIn('width="400" height="300"', ev["bodyHtml"])
            self.assertEqual(fetched, ["https://cdn.example/a.png"])
        finally:
            try:
                os.write(in_w, b'{"cmd":"shutdown"}\n')
            except OSError:
                pass
            os.close(in_w)
            thread.join(timeout=3)
            stdin_file.close()
            stdout_file.close()
            os.close(out_r)
            sys.stdin, sys.stdout = orig_stdin, orig_stdout
            gmailer._fetch_https_image = orig_fetch
            gmailer.gmail_get_valid = orig_gv
            gmailer.CONFIG_PATH = orig_config


if __name__ == "__main__":
    unittest.main()
