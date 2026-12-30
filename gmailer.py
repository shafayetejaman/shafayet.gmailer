#!/usr/bin/env python3
"""Gmailer helper: OAuth + Gmail polling + commands over JSON lines.

Stdlib only. No network calls are made by QML; this process owns all Gmail I/O.

Protocol (stdin/stdout, one JSON object per line):
  stdin commands:
    {"cmd":"poll"}                     # force poll now
    {"cmd":"refetch"}                  # cancel in-flight fetches and full resync all accounts
    {"cmd":"load_images"}              # opt-in body image load, returns local cache paths
    {"cmd":"list_accounts"}
    {"cmd":"mark_read","account":"a@x","id":"msgid"}
    {"cmd":"mark_all_read"}            # all accounts, all matching unread
    {"cmd":"open_mark_all_read","account":"a@x","id":"msgid"}
    {"cmd":"shutdown"}

  stdout events:
    {"type":"ready","accounts":[...]}
    {"type":"state","accounts":[{"email":...,"status":...,"error":...,"unread_count":...,"messages":[...]}]}
    {"type":"new_mail","account":"...","message":{...}}  # only for genuinely new mail
    {"type":"open_url","url":"..."}
    {"type":"message_images","account":"...","id":"...","bodyHtml":"..."}  # local file paths only
    {"type":"message_images_error","account":"...","id":"...","message":"..."}
    {"type":"info","message":"..."}
    {"type":"error","message":"..."}

Security: never log tokens, bodies, or codes. Email content is treated as untrusted by UI.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import re
import secrets
import selectors
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

SENSITIVE_DIR = Path(os.path.expanduser("~/.ssh/omarchy/gmailer"))
STATE_DIR = Path(os.path.expanduser("~/.local/state/omarchy/gmailer"))
CONFIG_PATH = SENSITIVE_DIR / "config.json"
TOKENS_DIR = SENSITIVE_DIR / "tokens"
STATE_PATH = STATE_DIR / "state.json"
SCOPE = "https://www.googleapis.com/auth/gmail.modify"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_API = "https://gmail.googleapis.com/gmail/v1/users/me"
QUERY = "in:inbox is:unread -category:promotions -category:social"
POLL_INTERVAL = 10.0
REQUEST_TIMEOUT = 20
MAX_MESSAGES = 100  # cap per account for UI/state/list; mark-all-read still covers all matching unread
USER_AGENT = "omarchy-gmailer/1.0"

# Body image loading (opt-in per message; see build_loaded_image_html).
IMAGE_CACHE_NAME = "images"
IMAGE_MAX_COUNT = 24
IMAGE_MAX_BYTES = 2 * 1024 * 1024
IMAGE_MAX_TOTAL = 10 * 1024 * 1024
IMAGE_MAX_DIM = 4000
IMAGE_REQUEST_TIMEOUT = 8
IMAGE_MAX_REDIRECTS = 5
IMAGE_CACHE_MAX_AGE = 24 * 3600
IMAGE_CACHE_MAX_BYTES = 50 * 1024 * 1024
IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|webp)$", re.I)
METADATA_WORKERS = 6  # concurrent metadata fetches during startup/full sync
_TOKEN_LOCK = threading.Lock()
_EMIT_LOCK = threading.Lock()

# Cancellation for in-flight Gmail fetches (polls, preview bodies, code lookup).
# Every fetch gets a generation and a cancel event. A refetch cancels all active
# generations; http_json polls the event between short socket reads and stops
# the request promptly instead of waiting for REQUEST_TIMEOUT.
_FETCH_LOCK = threading.Lock()
_FETCH_GEN = 0
_ACTIVE_FETCHES: dict[int, threading.Event] = {}
_FETCH_LOCAL = threading.local()


class FetchCancelled(Exception):
    pass


def _begin_fetch() -> tuple[int, threading.Event]:
    global _FETCH_GEN
    with _FETCH_LOCK:
        _FETCH_GEN += 1
        gen = _FETCH_GEN
        cancel = threading.Event()
        _ACTIVE_FETCHES[gen] = cancel
        return gen, cancel


def _end_fetch(gen: int) -> None:
    with _FETCH_LOCK:
        _ACTIVE_FETCHES.pop(gen, None)


def cancel_fetch(gen: int) -> bool:
    with _FETCH_LOCK:
        ev = _ACTIVE_FETCHES.get(gen)
    if ev is None:
        return False
    ev.set()
    return True


def cancel_all_fetches() -> int:
    """Signal every in-flight fetch to stop. Returns how many were active."""
    with _FETCH_LOCK:
        events = list(_ACTIVE_FETCHES.values())
    for ev in events:
        ev.set()
    return len(events)


@contextlib.contextmanager
def _fetch_scope(cancel: threading.Event):
    prev = getattr(_FETCH_LOCAL, "cancel", None)
    _FETCH_LOCAL.cancel = cancel
    try:
        yield
    finally:
        _FETCH_LOCAL.cancel = prev


def eprint(msg: str) -> None:
    # stderr is for diagnostics; never include secrets/mail bodies/codes.
    print(msg, file=sys.stderr, flush=True)


def emit(obj: dict[str, Any]) -> None:
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    with _EMIT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def _ensure_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def ensure_app_dir() -> None:
    _ensure_dir(SENSITIVE_DIR)
    _ensure_dir(TOKENS_DIR)
    _ensure_dir(STATE_DIR)


def _safe_write_json(path: Path, data: Any) -> None:
    ensure_app_dir()
    tmp = path.with_suffix(path.suffix + f".{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        return default


def load_config() -> dict[str, Any]:
    cfg = _read_json(CONFIG_PATH, {})
    if not isinstance(cfg, dict):
        cfg = {}
    cfg.setdefault("client_id", "")
    cfg.setdefault("client_secret", "")
    cfg.setdefault("accounts", [])  # list of {"email":...}
    if not isinstance(cfg.get("accounts"), list):
        cfg["accounts"] = []
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    _safe_write_json(CONFIG_PATH, cfg)


def load_state() -> dict[str, Any]:
    st = _read_json(STATE_PATH, {})
    if not isinstance(st, dict):
        st = {}
    st.setdefault("accounts", {})  # email -> account state
    if not isinstance(st.get("accounts"), dict):
        st["accounts"] = {}
    return st


STARTUP_NOTIFY_LIMIT = 5


def load_ui_settings() -> dict[str, Any]:
    data = _read_json(STATE_DIR / "plugin-settings.json", {})
    return data if isinstance(data, dict) else {}


def startup_notify_enabled() -> bool:
    val = load_ui_settings().get("notifyOnStartupUnread", True)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


def save_state(st: dict[str, Any]) -> None:
    _safe_write_json(STATE_PATH, st)


def token_path(email: str) -> Path:
    # email is used for filename; sanitize to avoid path traversal.
    safe = "".join(c for c in email if c.isalnum() or c in ".@_-")
    if not safe or safe != email:
        safe = hashlib.sha256(email.encode("utf-8")).hexdigest()
    return TOKENS_DIR / (safe + ".json")


def load_token(email: str) -> dict[str, Any] | None:
    data = _read_json(token_path(email), None)
    return data if isinstance(data, dict) else None


def save_token(email: str, token: dict[str, Any]) -> None:
    _safe_write_json(token_path(email), token)


def delete_token(email: str) -> None:
    p = token_path(email)
    try:
        p.unlink()
    except FileNotFoundError:
        pass


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_pkce() -> tuple[str, str]:
    verifier = b64url(os.urandom(40))
    challenge = b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def http_json(method: str, url: str, *, params: dict[str, Any] | None = None,
              data: dict[str, Any] | None = None, headers: dict[str, str] | None = None,
              form: dict[str, Any] | None = None, timeout: int = REQUEST_TIMEOUT) -> dict[str, Any]:
    if params:
        # doseq=True: Gmail's metadataHeaders is a repeated query param
        # (metadataHeaders=From&metadataHeaders=Subject); without it a list is
        # encoded as one string and Gmail returns no headers at all.
        q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
        url = url + ("&" if "?" in url else "?") + q
    body = None
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    if form is not None:
        body = urllib.parse.urlencode(form).encode("utf-8")
        req_headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif data is not None:
        body = json.dumps(data).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    cancel = getattr(_FETCH_LOCAL, "cancel", None)
    if cancel is not None:
        # Short socket timeouts let a cancelled/superseded fetch abort quickly
        # instead of holding the connection until REQUEST_TIMEOUT.
        deadline = time.monotonic() + timeout
        while True:
            if cancel.is_set():
                raise FetchCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NetworkError("timed out")
            try:
                with urllib.request.urlopen(req, timeout=min(2.0, remaining)) as resp:
                    chunks = []
                    while True:
                        if cancel.is_set():
                            raise FetchCancelled()
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                break
            except urllib.error.HTTPError as e:
                raw = e.read()
                detail: Any
                try:
                    detail = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    detail = raw.decode("utf-8", errors="replace")[:500]
                raise ApiError(e.code, detail) from None
            except urllib.error.URLError as e:
                if isinstance(e.reason, (TimeoutError, socket.timeout)):
                    if cancel.is_set():
                        raise FetchCancelled() from None
                    continue
                raise NetworkError(str(e.reason)) from None
            except (TimeoutError, socket.timeout):
                if cancel.is_set():
                    raise FetchCancelled() from None
                continue
    else:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            detail: Any
            try:
                detail = json.loads(raw.decode("utf-8", errors="replace"))
            except Exception:
                detail = raw.decode("utf-8", errors="replace")[:500]
            raise ApiError(e.code, detail) from None
        except urllib.error.URLError as e:
            raise NetworkError(str(e.reason)) from None
        except (TimeoutError, socket.timeout) as e:
            raise NetworkError(str(e)) from None
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise NetworkError("invalid JSON response") from e


class ApiError(Exception):
    def __init__(self, status: int, detail: Any):
        self.status = status
        self.detail = detail
        super().__init__(str(status))


class NetworkError(Exception):
    pass


def gmail_request(method: str, path: str, token: str, *, params: dict[str, Any] | None = None,
                  data: dict[str, Any] | None = None) -> dict[str, Any]:
    return http_json(method, GMAIL_API + path, params=params, data=data,
                     headers={"Authorization": f"Bearer {token}"})


def token_is_fresh(token: dict[str, Any], skew: int = 60) -> bool:
    exp = token.get("expires_at")
    return isinstance(exp, (int, float)) and exp > time.time() + skew


def refresh_access_token(cfg: dict[str, Any], token: dict[str, Any]) -> dict[str, Any]:
    # concurrent metadata fetches can all hit an expired token at once;
    # serialize refreshes so only one token rotation is in flight.
    with _TOKEN_LOCK:
        refresh = token.get("refresh_token")
        if not refresh:
            raise ApiError(401, "missing refresh_token")
        client_id = cfg.get("client_id", "")
        client_secret = cfg.get("client_secret", "")
        if not client_id or not client_secret:
            raise ApiError(401, "missing OAuth client credentials")
        resp = http_json("POST", TOKEN_URL, form={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        })
        new = dict(token)
        if resp.get("access_token"):
            new["access_token"] = resp["access_token"]
        if resp.get("refresh_token"):
            new["refresh_token"] = resp["refresh_token"]
        expires_in = resp.get("expires_in", 3600)
        try:
            new["expires_at"] = int(time.time()) + int(expires_in)
        except Exception:
            new["expires_at"] = int(time.time()) + 3600
        new["scope"] = resp.get("scope", token.get("scope", SCOPE))
        new["token_type"] = resp.get("token_type", token.get("token_type", "Bearer"))
        return new


def get_valid_token(cfg: dict[str, Any], email: str) -> dict[str, Any]:
    token = load_token(email)
    if not token:
        raise ApiError(401, "no token; run auth add")
    if token_is_fresh(token):
        return token
    refreshed = refresh_access_token(cfg, token)
    save_token(email, refreshed)
    return refreshed


def gmail_get_valid(method: str, path: str, cfg: dict[str, Any], email: str, *,
                    params: dict[str, Any] | None = None,
                    data: dict[str, Any] | None = None) -> dict[str, Any]:
    token = get_valid_token(cfg, email)
    try:
        return gmail_request(method, path, token.get("access_token", ""), params=params, data=data)
    except ApiError as e:
        if e.status == 401:
            refreshed = refresh_access_token(cfg, token)
            save_token(email, refreshed)
            return gmail_request(method, path, refreshed.get("access_token", ""), params=params, data=data)
        raise


def list_message_ids(cfg: dict[str, Any], email: str, *, limit: int | None = MAX_MESSAGES) -> list[str]:
    ids: list[str] = []
    page_token = None
    while True:
        params: dict[str, Any] = {"q": QUERY, "maxResults": 100, "includeSpamTrash": "false"}
        if page_token:
            params["pageToken"] = page_token
        resp = gmail_get_valid("GET", "/messages", cfg, email, params=params)
        for m in resp.get("messages", []) or []:
            mid = m.get("id")
            if isinstance(mid, str):
                ids.append(mid)
                if limit is not None and len(ids) >= limit:
                    return ids
        page_token = resp.get("nextPageToken")
        if not page_token:
            return ids


def _header_map(payload: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for h in (payload.get("headers") or []):
        name = (h.get("name") or "").lower()
        if name in ("from", "to", "subject", "date"):
            headers[name] = h.get("value") or ""
    return headers


def _part_header(part: dict[str, Any], header_name: str) -> str:
    wanted = header_name.lower()
    for h in (part.get("headers") or []):
        if (h.get("name") or "").lower() == wanted:
            return h.get("value") or ""
    return ""


def collect_attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect attachment/inline-image parts. Never returns body data."""
    out: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return out

    def walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        filename = (part.get("filename") or "").strip()
        body = part.get("body") or {}
        attachment_id = body.get("attachmentId")
        mime = (part.get("mimeType") or "application/octet-stream").strip() or "application/octet-stream"
        content_id = _part_header(part, "Content-ID").strip().strip("<>")
        disposition = _part_header(part, "Content-Disposition").lower()
        is_inline = "inline" in disposition or bool(content_id) or mime.lower().startswith("image/")
        size = body.get("size")
        # Include named attachments, or inline images with attachment ids/data refs.
        if filename or attachment_id or (mime.lower().startswith("image/") and (attachment_id or body.get("data"))):
            if not filename:
                ext = mime.split("/", 1)[1].split(";", 1)[0].strip() if "/" in mime else "bin"
                if ext == "jpeg":
                    ext = "jpg"
                filename = f"image.{ext or 'bin'}"
            out.append({
                "filename": filename,
                "mimeType": mime,
                "size": int(size) if isinstance(size, (int, float)) else 0,
                "attachmentId": attachment_id if isinstance(attachment_id, str) else "",
                "partId": str(part.get("partId") or ""),
                "isInline": bool(is_inline),
                "isImage": mime.lower().startswith("image/"),
                "contentId": content_id,
            })
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    # Deduplicate by attachmentId+filename+partId
    seen = set()
    uniq = []
    for a in out:
        k = (a.get("attachmentId"), a.get("filename"), a.get("partId"))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(a)
    return uniq


def get_message_metadata(cfg: dict[str, Any], email: str, msg_id: str) -> dict[str, Any] | None:
    try:
        resp = gmail_get_valid("GET", f"/messages/{urllib.parse.quote(msg_id, safe='')}", cfg, email,
                               params={"format": "metadata",
                                       "metadataHeaders": ["From", "Subject", "Date"],
                                       "fields": "id,threadId,historyId,internalDate,labelIds,snippet,payload/headers"})
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    payload = resp.get("payload") or {}
    headers = _header_map(payload)
    return {
        "id": resp.get("id", msg_id),
        "threadId": resp.get("threadId", ""),
        "historyId": str(resp.get("historyId", "")),
        "internalDate": str(resp.get("internalDate", "")),
        "from": headers.get("from", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "snippet": resp.get("snippet", "") or "",
        "labelIds": resp.get("labelIds", []) or [],
    }


ATTACH_CACHE_DIR = STATE_DIR / "attachments"


def _safe_filename(name: str) -> str:
    name = (name or "attachment").strip().replace(chr(0), "")
    name = os.path.basename(name.replace("\\", "/"))
    # keep simple safe chars
    cleaned = "".join(c for c in name if c.isalnum() or c in " ._-()[]")
    cleaned = cleaned.strip(" .") or "attachment"
    return cleaned[:120]


def _attachment_cache_path(email: str, msg_id: str, attachment_id: str, filename: str) -> Path:
    safe_email = "".join(c for c in email if c.isalnum() or c in ".@_-") or hashlib.sha256(email.encode()).hexdigest()[:16]
    safe_msg = "".join(c for c in msg_id if c.isalnum() or c in "._-") or hashlib.sha256(msg_id.encode()).hexdigest()[:16]
    safe_att = hashlib.sha256(((attachment_id or "") + "|" + filename).encode("utf-8", errors="replace")).hexdigest()[:24]
    d = ATTACH_CACHE_DIR / safe_email / safe_msg
    d.mkdir(parents=True, exist_ok=True)
    return d / (safe_att + "-" + _safe_filename(filename))


def fetch_attachment_bytes(cfg: dict[str, Any], email: str, msg_id: str, attachment_id: str) -> bytes:
    resp = gmail_get_valid("GET",
        f"/messages/{urllib.parse.quote(msg_id, safe='')}/attachments/{urllib.parse.quote(attachment_id, safe='')}",
        cfg, email, params={"fields": "data,size"})
    data = resp.get("data")
    if not isinstance(data, str) or not data:
        return b""
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def _find_part_by_id(payload: dict[str, Any], part_id: str) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if str(payload.get("partId") or "") == str(part_id):
        return payload
    for child in payload.get("parts") or []:
        if isinstance(child, dict):
            found = _find_part_by_id(child, part_id)
            if found:
                return found
    return None


def materialize_attachment(cfg: dict[str, Any], email: str, msg_id: str, attachment: dict[str, Any], *, download: bool = False) -> str:
    """Return local file path for an attachment, fetching/caching as needed."""
    attachment_id = str(attachment.get("attachmentId") or "")
    filename = _safe_filename(str(attachment.get("filename") or "attachment"))
    part_id = str(attachment.get("partId") or "")
    if download:
        target_dir = Path(os.path.expanduser("~/Downloads"))
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / filename
        if target.exists():
            stem = target.stem
            suf = target.suffix
            for i in range(1, 1000):
                cand = target_dir / f"{stem}-{i}{suf}"
                if not cand.exists():
                    target = cand
                    break
    else:
        cache_key = attachment_id or ("part:" + part_id)
        target = _attachment_cache_path(email, msg_id, cache_key, filename)
        if target.exists() and target.stat().st_size > 0:
            return str(target)

    data = b""
    if attachment_id:
        data = fetch_attachment_bytes(cfg, email, msg_id, attachment_id)
    elif part_id:
        resp = gmail_get_valid("GET", f"/messages/{urllib.parse.quote(msg_id, safe='')}", cfg, email,
                               params={"format": "full", "fields": "payload"})
        part = _find_part_by_id(resp.get("payload") or {}, part_id)
        body = (part or {}).get("body") or {}
        b64 = body.get("data")
        if isinstance(b64, str) and b64:
            pad = "=" * ((4 - len(b64) % 4) % 4)
            data = base64.urlsafe_b64decode((b64 + pad).encode("ascii"))
    if not data and not attachment_id and not part_id:
        raise ApiError(400, "missing attachment reference")

    tmp = target.with_suffix(target.suffix + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return str(target)


def decode_base64url(data: str) -> str:
    if not data:
        return ""
    # Gmail uses URL-safe base64 without padding.
    pad = "=" * ((4 - len(data) % 4) % 4)
    try:
        return base64.urlsafe_b64decode((data + pad).encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _strip_html_to_text(html: str, *, preserve_paragraphs: bool = False) -> str:
    """Convert HTML to plain text without rendering or loading remote content.

    With preserve_paragraphs, block elements become blank-line-separated
    paragraphs (matching Gmail's visual spacing) for the preview. Otherwise the
    text is compacted for verification-code discovery.
    """
    if not html:
        return ""
    import re
    s = html
    # Remove comments, script/style/noscript blocks.
    s = re.sub(r"(?is)<!--.*?-->", " ", s)
    s = re.sub(r"(?is)<(script|style|noscript|head)\b[^>]*>.*?</\1>", " ", s)
    # Line breaks for common block/line tags.
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    if preserve_paragraphs:
        # Table cells share a line, rows get a single break, and closing block
        # tags create one blank line between paragraphs (no double gaps).
        s = re.sub(r"(?i)</(td|th)\s*>", "  ", s)
        s = re.sub(r"(?i)</tr\s*>", "\n", s)
        s = re.sub(r"(?i)</(p|div|li|h[1-6]|table|section|article|header|footer|pre|blockquote)\s*>", "\n\n", s)
    else:
        s = re.sub(r"(?i)</(p|div|li|tr|td|th|h[1-6]|table|section|article|header|footer|pre|blockquote)\s*>", "\n", s)
    s = re.sub(r"(?i)<(p|div|li|tr|td|th|h[1-6]|table|section|article|header|footer|pre|blockquote)\b[^>]*>", " ", s)
    # Drop all remaining tags.
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    # Decode a small set of common entities.
    replacements = {
        "&nbsp;": " ",
        "&amp;": "&",
        "&lt;": "<",
        "&gt;": ">",
        "&quot;": '"',
        "&#39;": "'",
        "&apos;": "'",
    }
    for k, v in replacements.items():
        s = s.replace(k, v)
    # Numeric entities.
    def _num_ent(m: re.Match[str]) -> str:
        try:
            val = int(m.group(2), 16) if m.group(1) else int(m.group(2))
            if 0 <= val <= 0x10FFFF:
                return chr(val)
        except Exception:
            pass
        return " "
    s = re.sub(r"&#(x)?([0-9a-fA-F]+);", _num_ent, s)
    # Collapse whitespace while keeping the requested paragraph separation.
    s = s.replace("\r", "\n")
    s = re.sub(r"[ \t\f\v]+", " ", s)
    s = "\n".join(line.strip() for line in s.split("\n"))
    s = re.sub(r"\n{3,}", "\n\n" if preserve_paragraphs else "\n", s)
    if not preserve_paragraphs:
        s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def _html_to_preview_rich_text(html: str, *, image_sources: dict[str, dict[str, Any]] | None = None) -> str:
    """Convert untrusted email HTML into a minimal, safe Qt rich-text subset.

    Keeps bold/italic/underline/strike, monospace, relative font sizes and
    http(s) link labels close to the original HTML, while dropping scripts,
    styles and all other markup. Images are dropped unless image_sources maps
    their src to an already-validated local cache file. Line breaks match
    _strip_html_to_text(preserve_paragraphs=True), capped at two empty lines.
    """
    if not html:
        return ""
    import html as html_lib
    import re
    from html.parser import HTMLParser

    blocked = {"script", "style", "noscript", "head", "iframe", "object", "embed", "svg", "template", "title"}
    void = {"area", "base", "br", "col", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    block_end = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "section",
                 "article", "header", "footer", "pre", "blockquote", "ul", "ol", "td", "th", "tr"}
    max_font = 20
    heading_size = {"h1": 20, "h2": 18, "h3": 17, "h4": 16, "h5": 15, "h6": 15}
    font_size_map = {1: 11, 2: 12, 3: 14, 4: 15, 5: 17, 6: 18, 7: 20}
    inline_map = {"b": "b", "strong": "b", "i": "i", "em": "i", "cite": "i",
                  "u": "u", "ins": "u", "s": "s", "del": "s", "strike": "s"}
    mono_tags = {"code", "tt", "kbd", "samp"}

    def _px_from_style(style: str) -> int:
        m = re.search(r"(?:^|;)\s*font-size\s*:\s*(\d+(?:\.\d+)?)\s*(px|pt|em|rem|%)", style, re.I)
        if not m:
            return 0
        try:
            n = float(m.group(1))
            unit = m.group(2).lower()
            if unit == "px":
                px = n
            elif unit == "pt":
                px = n * 4 / 3
            else:
                px = n * (15 if unit in ("em", "rem") else 0.15)
            return max(10, min(max_font, round(px)))
        except Exception:
            return 0

    def _bold_from_style(style: str) -> bool:
        return bool(re.search(r"(?:^|;)\s*font-weight\s*:\s*(bold|bolder|[6-9]00)\b", style, re.I))

    def _safe_href(raw: str) -> str:
        href = html_lib.unescape(raw or "").strip()
        return href if re.match(r"^https?://", href, re.I) else ""

    class _Sanitizer(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []
            # Stack of emitted opening tags; "" marks a block boundary.
            self.stack: list[str] = []
            self.ignored: list[str] = []
            self.image_sources = image_sources

        def _emit_img(self, attr: dict[str, str | None]) -> None:
            if self.image_sources is None:
                return
            src = html_lib.unescape(attr.get("src") or "").strip()
            resolved = self.image_sources.get(src)
            if resolved and _is_allowed_image_src(str(resolved.get("src") or "")):
                w, h = resolved.get("width", 0), resolved.get("height", 0)
                tag = '<img src="' + html_lib.escape(str(resolved["src"]), quote=True) + '"'
                for name, val in (("width", w), ("height", h)):
                    if isinstance(val, int) and 0 < val <= IMAGE_MAX_DIM:
                        tag += f' {name}="{val}"'
                self._emit(tag + " />")
                return
            # A failed image shows its alt text (plain, escaped).
            alt = html_lib.unescape(attr.get("alt") or "").strip()
            if alt:
                self._text(alt)

        def _emit(self, text: str) -> None:
            if not self.ignored:
                self.parts.append(text)

        def _text(self, data: str) -> None:
            if not self.ignored:
                cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", data)
                if cleaned:
                    self._emit(html_lib.escape(re.sub(r"[ \t\r\f\v]+", " ", cleaned), quote=False))

        def handle_data(self, data: str) -> None:
            self._text(data)

        def handle_entityref(self, name: str) -> None:
            self._text(f"&{name};")

        def handle_charref(self, name: str) -> None:
            self._text(f"&#{name};")

        def handle_comment(self, data: str) -> None:
            pass

        def handle_decl(self, decl: str) -> None:
            pass

        def handle_pi(self, data: str) -> None:
            pass

        def unknown_decl(self, data: str) -> None:
            pass

        def _open(self, wrappers: list[str], boundary: bool = False) -> None:
            if boundary:
                self.stack.append("")
            for w in wrappers:
                self.stack.append(w)
                self._emit("<" + w + ">")

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            tag = tag.lower()
            attr = {k.lower(): (v or "") for k, v in attrs}
            if tag in blocked:
                if tag not in void:
                    self.ignored.append(tag)
                return
            if self.ignored:
                return
            if tag == "br":
                self._emit("<br />")
            elif tag == "hr":
                self._emit("<br /><br /><hr /><br /><br />")
            elif tag == "img":
                self._emit_img(attr)
            elif tag == "li":
                self.stack.append("")
                self._emit("•&nbsp;")
            elif tag in inline_map:
                self._open([inline_map[tag]])
            elif tag in mono_tags:
                self._open(['span style="font-family:monospace;"'])
            elif tag == "a":
                href = _safe_href(attr.get("href", ""))
                self._open(['a href="' + html_lib.escape(href, quote=True) + '"'] if href else [], boundary=True)
            elif tag in heading_size:
                self._open([f'span style="font-size:{heading_size[tag]}px;"', "b"], boundary=True)
            elif tag in ("font", "span", "p", "div", "td", "th", "small", "big", "blockquote", "pre",
                         "table", "section", "article", "header", "footer", "ul", "ol"):
                size = 0
                if tag == "small":
                    size = 12
                elif tag == "big":
                    size = 17
                elif tag == "font":
                    try:
                        lvl = int(attr.get("size", "0"))
                        size = font_size_map.get(lvl, 0) if 1 <= lvl <= 7 else _px_from_style(attr.get("size", ""))
                    except ValueError:
                        pass
                style = attr.get("style", "")
                size = _px_from_style(style) or size
                bold = _bold_from_style(style) or tag == "th"
                wrappers = []
                if size:
                    wrappers.append(f'span style="font-size:{size}px;"')
                if bold:
                    wrappers.append("b")
                self._open(wrappers, boundary=True)

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            tag = tag.lower()
            if tag == "br":
                self._emit("<br />")
            elif tag == "hr":
                self._emit("<br /><br /><hr /><br /><br />")
            elif tag == "img":
                if not self.ignored:
                    self._emit_img({k.lower(): (v or "") for k, v in attrs})

        def handle_endtag(self, tag: str) -> None:
            tag = tag.lower()
            if self.ignored:
                if tag == self.ignored[-1]:
                    self.ignored.pop()
                return
            target = inline_map.get(tag, "a" if tag == "a" else "")
            # Unwind wrappers opened inside this element, stopping at its block
            # boundary (or after the matching inline wrapper), then add spacing.
            while self.stack:
                top = self.stack.pop()
                if not top:
                    break
                self._emit("</" + top.split(" ", 1)[0] + ">")
                if target and top.split(" ", 1)[0] == target:
                    break
            if tag in block_end:
                self._emit("&nbsp;&nbsp;" if tag in ("td", "th") else "<br />" if tag == "tr" else "<br /><br />")

        def finish(self) -> str:
            while self.stack:
                top = self.stack.pop()
                if top:
                    self._emit("</" + top.split(" ", 1)[0] + ">")
            s = "".join(self.parts)
            # Clean whitespace around line breaks and cap blank lines at two.
            s = re.sub(r"[ \t]+", " ", s)
            s = re.sub(r"<br />\s+", "<br />", s)
            s = re.sub(r"(?:\s|&nbsp;)+<br />", "<br />", s)
            s = re.sub(r"(?:\s|&nbsp;)+<hr />", "<hr />", s)
            s = re.sub(r"(?:&nbsp;)+$", "", s)
            s = re.sub(r"(?:<br />\s*){4,}", "<br /><br /><br />", s)
            s = re.sub(r"^(?:<br />\s*)+", "", s)
            s = re.sub(r"(?:\s*<br />)+$", "", s)
            return s.strip()

    parser = _Sanitizer()
    parser.feed(html)
    parser.close()
    return parser.finish()


def extract_text_from_payload(payload: dict[str, Any], *, display: bool = False) -> str:
    """Extract plain text from a Gmail message payload.

    For code detection both text/plain and text/html are combined. For display,
    prefer stripped text/html (visible link labels, no raw hrefs) and fall back
    to text/plain, so the same message isn't shown twice. Never renders HTML or
    loads remote content.
    """
    if not isinstance(payload, dict):
        return ""

    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data")
        if isinstance(data, str) and data:
            if mime == "text/plain":
                plain_parts.append(decode_base64url(data).replace("\r\n", "\n").replace("\r", "\n"))
            elif mime == "text/html":
                html_parts.append(_strip_html_to_text(decode_base64url(data), preserve_paragraphs=display))
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    plain_text = "\n".join(p for p in plain_parts if p.strip())
    html_text = "\n".join(h for h in html_parts if h.strip())
    if display:
        # Prefer the HTML part's visible text so link labels show instead of
        # raw hrefs from the plain-text alternative; fall back to plain text.
        return html_text or plain_text
    # Include both: some messages put the code only in the HTML alternative.
    if plain_text and html_text:
        return plain_text + "\n" + html_text
    if plain_text:
        return plain_text
    if html_text:
        return html_text
    # Single-part non-text or unknown: try body.data as plain text.
    body = payload.get("body") or {}
    data = body.get("data")
    if isinstance(data, str) and data:
        text = decode_base64url(data)
        # If it looks like HTML, strip it.
        if "<" in text and ">" in text:
            return _strip_html_to_text(text, preserve_paragraphs=display)
        return text
    return ""


def extract_preview_html(payload: dict[str, Any], *, image_sources: dict[str, dict[str, Any]] | None = None) -> str:
    """Build a sanitized Qt rich-text preview from a message's HTML part(s)."""
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []

    def walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data")
        if isinstance(data, str) and data and mime == "text/html":
            parts.append(_html_to_preview_rich_text(decode_base64url(data), image_sources=image_sources))
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    if not parts:
        body = payload.get("body") or {}
        data = body.get("data")
        if isinstance(data, str) and data:
            text = decode_base64url(data)
            if "<" in text and ">" in text:
                parts.append(_html_to_preview_rich_text(text, image_sources=image_sources))
    return "<br /><br />".join(p for p in parts if p.strip())


# --- Opt-in body image loading ------------------------------------------------
# Image references are discovered without any network request. Only when the
# user explicitly loads images does the helper fetch them, validate the content,
# and put local cache files (never remote URLs) into the preview HTML.


def image_cache_dir() -> Path:
    return STATE_DIR / IMAGE_CACHE_NAME


def _is_allowed_image_src(src: str, cache_dir: Path | None = None) -> bool:
    """Only file:// paths directly inside the gmailer image cache are allowed."""
    raw = (src or "").strip()
    if not raw.lower().startswith("file://") or re.search(r"[\x00-\x1f\x7f?#]", raw):
        return False
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "file" or parsed.netloc:
        return False
    root = os.path.normpath(str((cache_dir or image_cache_dir())))
    path = os.path.normpath(urllib.parse.unquote(parsed.path))
    parent, name = os.path.split(path)
    return (parent == root and IMAGE_NAME_RE.fullmatch(name) is not None
            and ".." not in name and IMAGE_EXT_RE.search(name) is not None)


def collect_preview_image_refs(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Return ordered {src, alt} refs from HTML parts without fetching anything."""
    if not isinstance(payload, dict):
        return []
    import html as html_lib
    from html.parser import HTMLParser

    class _ImgCollector(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.items: list[dict[str, str]] = []

        def _add(self, attrs: list[tuple[str, str | None]]) -> None:
            a = {k.lower(): (v or "") for k, v in attrs}
            src = html_lib.unescape(a.get("src") or "").strip()
            if src:
                self.items.append({"src": src, "alt": html_lib.unescape(a.get("alt") or "").strip()})

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() == "img":
                self._add(attrs)

        def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() == "img":
                self._add(attrs)

        def handle_comment(self, data: str) -> None:
            pass

    refs: list[dict[str, str]] = []

    def walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        mime = (part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data")
        if isinstance(data, str) and data and mime == "text/html":
            collector = _ImgCollector()
            collector.feed(decode_base64url(data))
            collector.close()
            refs.extend(collector.items)
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    if not refs:
        body = payload.get("body") or {}
        data = body.get("data")
        if isinstance(data, str) and data:
            text = decode_base64url(data)
            if "<" in text and ">" in text:
                collector = _ImgCollector()
                collector.feed(text)
                collector.close()
                refs.extend(collector.items)
    return refs


def collect_cid_parts(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map Content-ID -> MIME part for inline cid: images."""
    out: dict[str, dict[str, Any]] = {}

    def walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        cid = _part_header(part, "Content-ID").strip().strip("<>")
        if cid:
            out.setdefault(cid, part)
        for child in part.get("parts") or []:
            if isinstance(child, dict):
                walk(child)

    walk(payload)
    return out


def message_has_images(payload: dict[str, Any], cid_map: dict[str, dict[str, Any]] | None = None) -> bool:
    """True if the HTML body references a loadable https or cid: image."""
    cid_map = cid_map if cid_map is not None else collect_cid_parts(payload)
    lower_cids = {k.lower() for k in cid_map}
    for ref in collect_preview_image_refs(payload):
        src = ref["src"]
        low = src.lower()
        if low.startswith("https://"):
            return True
        if low.startswith("cid:") and src[4:].strip().strip("<>").lower() in lower_cids:
            return True
    return False


def _check_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    candidate = ip
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        candidate = ip.ipv4_mapped
    if (candidate.is_loopback or candidate.is_private or candidate.is_link_local
            or candidate.is_multicast or candidate.is_reserved or candidate.is_unspecified
            or not candidate.is_global):
        raise ValueError("blocked address")


def _validate_image_host(host: str) -> list[str]:
    """Resolve host and check every IP; return the checked IP strings."""
    host = (host or "").strip().lower().rstrip(".")
    if not host or len(host) > 253 or any(c in host for c in " \t\r\n/\\@"):
        raise ValueError("bad host")
    if host == "localhost" or host.endswith((".local", ".localhost", ".localdomain")):
        raise ValueError("local host")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        _check_public_ip(literal)
        return [str(literal)]
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as e:
        raise ValueError("dns failed") from e
    ips: list[str] = []
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr.split("%")[0])
        except ValueError:
            raise ValueError("bad resolved address") from None
        _check_public_ip(ip)
        ips.append(str(ip))
    if not ips:
        raise ValueError("no addresses")
    return ips


def _validate_image_url(url: str) -> tuple[str, int, list[str]]:
    """Validate an https image URL; return (host, port, checked IPs)."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or parsed.username is not None or parsed.password is not None:
        raise ValueError("bad url scheme")
    host = parsed.hostname or ""
    try:
        port = parsed.port or 443
    except ValueError:
        raise ValueError("bad port") from None
    if port != 443:
        raise ValueError("bad port")
    return host, port, _validate_image_host(host)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a pre-validated IP while keeping TLS SNI/Host/cert on the hostname.

    connect() is overridden directly because CPython's C-accelerated
    HTTPConnection.connect does not dispatch to a Python _create_connection
    override.
    """

    def __init__(self, host: str, port: int, pinned_ip: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _fetch_https_image(url: str) -> bytes:
    """Fetch one https image, re-validating every redirect and checking every resolved IP.

    Sends no cookies or referrer, enforces the byte limit and request timeout.
    """
    deadline = time.monotonic() + IMAGE_REQUEST_TIMEOUT
    current = url
    for _ in range(IMAGE_MAX_REDIRECTS + 1):
        cancel = getattr(_FETCH_LOCAL, "cancel", None)
        if cancel is not None and cancel.is_set():
            raise FetchCancelled()
        host, port, ips = _validate_image_url(current)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("image timeout")
        parsed = urllib.parse.urlsplit(current)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        conn = _PinnedHTTPSConnection(host, port, ips[0], min(IMAGE_REQUEST_TIMEOUT, remaining))
        try:
            # http.client sends no cookies and we add no Referer header.
            conn.request("GET", path, headers={
                "User-Agent": USER_AGENT,
                "Accept": "image/png,image/jpeg,image/gif,image/webp,*/*;q=0.8",
                "Accept-Encoding": "identity",
                "Connection": "close",
            })
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                if not location:
                    raise ValueError("redirect without location")
                current = urllib.parse.urljoin(current, location)
                continue
            if resp.status != 200:
                raise ValueError("image http status")
            declared = resp.getheader("Content-Length")
            if declared and declared.isdigit() and int(declared) > IMAGE_MAX_BYTES:
                raise ValueError("image too large")
            chunks: list[bytes] = []
            total = 0
            while total <= IMAGE_MAX_BYTES:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("image timeout")
                if conn.sock is not None:
                    conn.sock.settimeout(remaining)
                chunk = resp.read(min(65536, IMAGE_MAX_BYTES + 1 - total))
                if not chunk:
                    break
                total += len(chunk)
                if total > IMAGE_MAX_BYTES:
                    raise ValueError("image too large")
                chunks.append(chunk)
            else:
                raise ValueError("image too large")
            return b"".join(chunks)
        finally:
            conn.close()
    raise ValueError("too many redirects")


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            return None
        seglen = struct.unpack(">H", data[i:i + 2])[0]
        if seglen < 2 or i + seglen > n:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF) and seglen >= 7:
            h, w = struct.unpack(">HH", data[i + 3:i + 7])
            return w, h
        i += seglen
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 20:
        return None
    kind = data[12:16]
    if kind == b"VP8X" and len(data) >= 30:
        return (int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1)
    if kind == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
        return (struct.unpack("<H", data[26:28])[0] & 0x3FFF, struct.unpack("<H", data[28:30])[0] & 0x3FFF)
    if kind == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
    return None


def _image_format_and_size(data: bytes) -> tuple[str, int, int] | None:
    """Check image type by file content, returning (ext, width, height) or None."""
    if not data or len(data) > IMAGE_MAX_BYTES:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 24 or data[12:16] != b"IHDR":
            return None
        w, h = struct.unpack(">II", data[16:24])
        ext = "png"
    elif data.startswith(b"\xff\xd8\xff"):
        wh = _jpeg_dimensions(data)
        if wh is None:
            return None
        w, h = wh
        ext = "jpg"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        if len(data) < 10:
            return None
        w, h = struct.unpack("<HH", data[6:10])
        ext = "gif"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        wh = _webp_dimensions(data)
        if wh is None:
            return None
        w, h = wh
        ext = "webp"
    else:
        return None
    if w <= 0 or h <= 0 or w > IMAGE_MAX_DIM or h > IMAGE_MAX_DIM:
        return None
    return ext, w, h


def _cleanup_image_cache() -> None:
    d = image_cache_dir()
    try:
        entries: list[tuple[float, int, Path]] = []
        now = time.time()
        for p in d.iterdir():
            try:
                st = p.stat()
            except OSError:
                continue
            age = now - st.st_mtime
            if not p.is_file():
                continue
            if p.name.endswith(".tmp"):
                if age > 3600:
                    try:
                        p.unlink()
                    except OSError:
                        pass
                continue
            if IMAGE_NAME_RE.fullmatch(p.name) is None or IMAGE_EXT_RE.search(p.name) is None:
                continue
            if age > IMAGE_CACHE_MAX_AGE:
                try:
                    p.unlink()
                except OSError:
                    pass
            else:
                entries.append((st.st_mtime, st.st_size, p))
        total = sum(e[1] for e in entries)
        if total > IMAGE_CACHE_MAX_BYTES:
            entries.sort()
            for _, size, p in entries:
                if total <= IMAGE_CACHE_MAX_BYTES:
                    break
                try:
                    p.unlink()
                    total -= size
                except OSError:
                    pass
    except FileNotFoundError:
        pass


def _store_image(data: bytes, ext: str, cache_key: str) -> Path:
    d = image_cache_dir()
    _ensure_dir(d)
    digest = hashlib.sha256(cache_key.encode("utf-8", errors="replace") + b"\x00" + data).hexdigest()[:32]
    name = digest + "." + ext
    target = d / name
    if target.exists() and target.stat().st_size == len(data):
        try:
            os.chmod(target, 0o600)
            os.utime(target, None)
        except OSError:
            pass
        return target
    tmp = d / (name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def _part_image_bytes(part: dict[str, Any], cfg: dict[str, Any], email: str, msg_id: str) -> bytes:
    body = part.get("body") or {}
    b64 = body.get("data")
    if isinstance(b64, str) and b64:
        pad = "=" * ((4 - len(b64) % 4) % 4)
        return base64.urlsafe_b64decode((b64 + pad).encode("ascii"))
    attachment_id = body.get("attachmentId")
    if isinstance(attachment_id, str) and attachment_id:
        return fetch_attachment_bytes(cfg, email, msg_id, attachment_id)
    return b""


def _scale_image_dimensions(w: int, h: int, cap_width: int) -> tuple[int, int]:
    if w > cap_width:
        return cap_width, max(1, round(h * cap_width / w))
    return w, h


def build_loaded_image_html(payload: dict[str, Any], *, email: str = "", msg_id: str = "",
                            cfg: dict[str, Any] | None = None, max_width: int = 0) -> str:
    """Resolve body images into local cache files and render them in place.

    Only https: and inline cid: sources are considered; anything that fails
    validation is left out so the sanitizer shows its alt text instead.
    """
    refs = collect_preview_image_refs(payload)
    cid_map = collect_cid_parts(payload)
    lower_cids = {k.lower(): v for k, v in cid_map.items()}
    cap_width = max(100, min(1200, int(max_width or 480)))
    sources: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    total = 0
    count = 0
    attempted = 0
    for ref in refs:
        cancel = getattr(_FETCH_LOCAL, "cancel", None)
        if cancel is not None and cancel.is_set():
            raise FetchCancelled()
        src = ref["src"]
        if src in seen:
            continue
        seen.add(src)
        if attempted >= IMAGE_MAX_COUNT or total >= IMAGE_MAX_TOTAL:
            continue
        low = src.lower()
        try:
            if low.startswith("https://"):
                attempted += 1
                data = _fetch_https_image(src)
                cache_key = "https|" + src
            elif low.startswith("cid:"):
                cid = src[4:].strip().strip("<>")
                part = cid_map.get(cid) or lower_cids.get(cid.lower())
                if part is None:
                    continue
                attempted += 1
                data = _part_image_bytes(part, cfg or {}, email, msg_id)
                cache_key = "cid|" + email + "|" + msg_id + "|" + cid.lower()
            else:
                continue
            if not (0 < len(data) <= IMAGE_MAX_BYTES) or total + len(data) > IMAGE_MAX_TOTAL:
                continue
            info = _image_format_and_size(data)
            if info is None:
                continue
            ext, w, h = info
            target = _store_image(data, ext, cache_key)
            dw, dh = _scale_image_dimensions(w, h, cap_width)
            sources[src] = {"src": target.as_uri(), "width": dw, "height": dh}
            total += len(data)
            count += 1
        except Exception:
            # A failed image must never leak a remote URL to QML; its alt text
            # is emitted by the rich-text sanitizer.
            continue
    return extract_preview_html(payload, image_sources=sources)


def _full_message_payload(cfg: dict[str, Any], email: str, msg_id: str) -> dict[str, Any] | None:
    try:
        resp = gmail_get_valid("GET", f"/messages/{urllib.parse.quote(msg_id, safe='')}", cfg, email,
                               params={"format": "full", "fields": "payload"})
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    return resp.get("payload") or {}


def get_message_full(cfg: dict[str, Any], email: str, msg_id: str) -> dict[str, Any] | None:
    """Fetch a full message. Returns headers, combined text (codes), display text and attachments."""
    try:
        resp = gmail_get_valid("GET", f"/messages/{urllib.parse.quote(msg_id, safe='')}", cfg, email,
                               params={"format": "full",
                                       "fields": "id,threadId,historyId,internalDate,labelIds,snippet,payload"})
    except ApiError as e:
        if e.status == 404:
            return None
        raise
    payload = resp.get("payload") or {}
    headers = _header_map(payload)
    attachments = collect_attachments(payload)
    return {
        "id": resp.get("id", msg_id),
        "threadId": resp.get("threadId", ""),
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "snippet": resp.get("snippet", "") or "",
        "bodyText": extract_text_from_payload(payload),
        "displayText": extract_text_from_payload(payload, display=True),
        "displayHtml": extract_preview_html(payload),
        "hasImages": message_has_images(payload),
        "attachments": attachments,
    }


def codes_from_full_message(msg: dict[str, Any] | None) -> list[str]:
    if not msg:
        return []
    haystack = (msg.get("subject") or "") + "\n" + (msg.get("bodyText") or "")
    # Fallback to snippet only if body extraction yielded nothing at all.
    if not (msg.get("bodyText") or "").strip():
        haystack = (msg.get("subject") or "") + "\n" + (msg.get("snippet") or "")
    return extract_code_candidates(haystack)


def codes_and_full_message(cfg: dict[str, Any], email: str, msg_id: str) -> tuple[list[str], dict[str, Any] | None]:
    msg = get_message_full(cfg, email, msg_id)
    if not msg:
        return [], None
    return codes_from_full_message(msg), msg


def codes_for_message(cfg: dict[str, Any], email: str, msg_id: str) -> list[str]:
    codes, _ = codes_and_full_message(cfg, email, msg_id)
    return codes


def code_action_from_codes(codes: list[str]) -> str:
    if len(codes) == 1:
        return "copy"
    if len(codes) > 1:
        return "choose"
    return "open"


def code_action_for_message(cfg: dict[str, Any], email: str, msg_id: str) -> str:
    """Return 'copy', 'choose', or 'open' for a message. On failure, raises."""
    return code_action_from_codes(codes_for_message(cfg, email, msg_id))


def fetch_messages(cfg: dict[str, Any], email: str, ids: list[str]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for mid in ids:
        msg = get_message_metadata(cfg, email, mid)
        if msg:
            messages.append(msg)
    # newest first by internalDate
    def key(m: dict[str, Any]) -> int:
        try:
            return int(m.get("internalDate") or "0")
        except Exception:
            return 0
    messages.sort(key=key, reverse=True)
    return messages


def gmail_profile_history_id(cfg: dict[str, Any], email: str) -> str:
    resp = gmail_get_valid("GET", "/profile", cfg, email, params={"fields": "historyId"})
    return str(resp.get("historyId", ""))


def normalize_gmail_email(profile: dict[str, Any], fallback: str) -> str:
    addr = profile.get("emailAddress")
    if isinstance(addr, str) and addr:
        return addr
    return fallback


def get_profile(cfg: dict[str, Any], email: str) -> dict[str, Any]:
    return gmail_get_valid("GET", "/profile", cfg, email, params={"fields": "emailAddress,historyId,messagesTotal,threadsTotal"})


def mark_all_read_for_all_accounts_standalone(cfg: dict[str, Any]) -> dict[str, str]:
    """Mark all matching unread as read for all configured accounts.

    Used by notify-click. Does not mutate daemon runtime/state files.
    """
    errors: dict[str, str] = {}
    for email in configured_account_emails(cfg):
        try:
            ids = list_message_ids(cfg, email, limit=None)
            if ids:
                mark_messages_read(cfg, email, ids)
        except ApiError as e:
            errors[email] = f"API error {e.status}"
        except NetworkError:
            errors[email] = "Network error"
        except Exception:
            errors[email] = "Unexpected error"
    return errors


def parse_from_header(value: str) -> dict[str, str]:
    # Keep simple; do not attempt MIME decoding beyond basic safe trim.
    value = (value or "").strip()
    name = value
    addr = ""
    if "<" in value and ">" in value:
        try:
            name_part, rest = value.rsplit("<", 1)
            addr = rest.split(">", 1)[0].strip()
            name = name_part.strip().strip('"').strip("'")
        except Exception:
            name = value
            addr = ""
    if not name:
        name = addr or value or "Unknown"
    return {"name": name, "address": addr}


def extract_code_candidates(text: str) -> list[str]:
    """Return candidate verification codes (digits only) from text.

    Rules:
    - 4-8 digit codes, optionally split by a single space or hyphen in middle.
    - Must be near code/OTP/verification/passcode words.
    - Ignore years, prices, phone numbers.
    """
    if not text:
        return []
    lowered = text.lower()
    keywords = ["code", "otp", "verification", "passcode", "one-time", "one time", "security code", "login code"]
    has_keyword = any(k in lowered for k in keywords)
    if not has_keyword:
        return []

    import re

    candidates: list[str] = []
    # Find digit groups with optional separator (single space/hyphen in middle).
    # Prefer split forms first by scanning a combined pattern that allows 4-8 total digits.
    for m in re.finditer(r"(?<![\d$+])(\d{4}[- ]\d{4}|\d{3}[- ]\d{3}|\d{2}[- ]\d{4}|\d{4}[- ]\d{2}|\d{3}[- ]\d{2}|\d{2}[- ]\d{3}|\d{4,8})(?![\d%])", text):
        raw = m.group(1)
        digits = re.sub(r"[- ]", "", raw)
        if not (4 <= len(digits) <= 8) or not digits.isdigit():
            continue
        start, end = m.span(1)
        before = text[max(0, start - 24):start]
        after = text[end:end + 24]
        context = (before + " " + after).lower()

        # Ignore prices / decimals / percentages.
        if "$" in before[-2:] or "€" in before[-2:] or "£" in before[-2:]:
            continue
        if "%" in after[:2]:
            continue
        if "." in before[-1:] or "," in before[-1:]:
            continue

        # Ignore phone-like contexts.
        phone_markers = ["tel", "phone", "call", "+", "fax"]
        if any(p in context for p in phone_markers):
            continue
        # Ignore if adjacent to more phone digits/punctuation patterns.
        if re.search(r"[+()\-\s]\d{2,}[-\s()]+\d", context) and len(digits) >= 6:
            # could still be OTP split; only skip when '+' or 'tel/phone/call' already handled.
            pass

        # Ignore years (1900-2099) unless explicitly very code-like nearby.
        if len(digits) == 4:
            try:
                year = int(digits)
            except Exception:
                year = -1
            if 1900 <= year <= 2099:
                near = (text[max(0, start-16):start] + " " + text[end:end+16]).lower()
                if not re.search(r"\b(code|otp|pin|passcode|verification|is|:)", near):
                    continue
                # common false positive: "in 2024", "© 2024"
                if re.search(r"\b(in|since|year|copyright|©)\s*$", text[max(0,start-20):start].lower()):
                    continue

        # Prefer candidates near keywords; compute proximity.
        nearest = None
        for k in keywords:
            pos = lowered.find(k)
            while pos != -1:
                # distance from keyword to match
                dist = min(abs(start - pos), abs(pos - end))
                if nearest is None or dist < nearest:
                    nearest = dist
                pos = lowered.find(k, pos + 1)
        if nearest is None:
            continue
        # Within a reasonable window.
        if nearest > 120:
            continue

        candidates.append(digits)

    # Deduplicate preserving order.
    seen = set()
    out = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    # Use wl-copy through stdin; argument array, no shell.
    try:
        import subprocess
        p = subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE)
        assert p.stdin is not None
        p.stdin.write(text.encode("utf-8"))
        p.stdin.close()
        rc = p.wait(timeout=5)
        if rc == 0:
            return True, ""
        return False, f"wl-copy exited with {rc}"
    except FileNotFoundError:
        return False, "wl-copy not found"
    except Exception as e:
        return False, str(e)


class OAuthCallbackHandler(BaseHTTPRequestHandler):
    server_version = "GmailerOAuth/1.0"

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"Not found")
            return
        qs = urllib.parse.parse_qs(parsed.query)
        self.server.oauth_result = {k: v[0] for k, v in qs.items() if v}  # type: ignore[attr-defined]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<html><body><h3>Gmailer authorized.</h3>You can close this window.</body></html>")

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def run_oauth_flow(cfg: dict[str, Any]) -> dict[str, Any]:
    client_id = cfg.get("client_id", "")
    client_secret = cfg.get("client_secret", "")
    if not client_id or not client_secret:
        raise RuntimeError("Missing client_id/client_secret. Run: gmailer.py auth setup")

    verifier, challenge = make_pkce()
    state = b64url(os.urandom(24))

    # Bind ephemeral loopback port.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    port = sock.getsockname()[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    auth_url = AUTH_URL + "?" + urllib.parse.urlencode(params)

    httpd = HTTPServer(("127.0.0.1", port), OAuthCallbackHandler, bind_and_activate=False)
    httpd.socket = sock
    httpd.server_bind = lambda: None  # already bound
    httpd.server_activate = lambda: None
    httpd.oauth_result = None  # type: ignore[attr-defined]
    httpd.timeout = 300

    print(f"Opening browser for Google authorization...\nIf it does not open, visit:\n{auth_url}\n")
    try:
        webbrowser.open(auth_url, new=1, autoraise=True)
    except Exception:
        pass

    deadline = time.time() + 300
    while time.time() < deadline:
        httpd.handle_request()
        result = getattr(httpd, "oauth_result", None)
        if result:
            break
    else:
        raise RuntimeError("OAuth timed out waiting for callback")

    result = getattr(httpd, "oauth_result", None) or {}
    if result.get("state") != state:
        raise RuntimeError("OAuth state mismatch")
    if "error" in result:
        raise RuntimeError(f"OAuth error: {result.get('error')}")
    code = result.get("code")
    if not code:
        raise RuntimeError("OAuth callback missing code")

    token = http_json("POST", TOKEN_URL, form={
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    })
    if "expires_in" in token:
        try:
            token["expires_at"] = int(time.time()) + int(token["expires_in"])
        except Exception:
            token["expires_at"] = int(time.time()) + 3600
    return token


def cmd_auth_setup(args: argparse.Namespace) -> int:
    ensure_app_dir()
    cfg = load_config()
    client_id = args.client_id
    client_secret = args.client_secret
    if not client_id:
        client_id = input("Google OAuth client_id: ").strip()
    if not client_secret:
        client_secret = input("Google OAuth client_secret: ").strip()
    if not client_id or not client_secret:
        print("client_id and client_secret are required", file=sys.stderr)
        return 2
    cfg["client_id"] = client_id
    cfg["client_secret"] = client_secret
    save_config(cfg)
    print(f"Saved OAuth client config to {CONFIG_PATH}")
    return 0


def cmd_auth_add(args: argparse.Namespace) -> int:
    ensure_app_dir()
    cfg = load_config()
    if not cfg.get("client_id") or not cfg.get("client_secret"):
        print("Missing OAuth client config. Run: gmailer.py auth setup", file=sys.stderr)
        return 2
    token = run_oauth_flow(cfg)
    # Resolve actual account email.
    access = token.get("access_token", "")
    profile = gmail_request("GET", "/profile", access, params={"fields": "emailAddress,historyId"})
    email = normalize_gmail_email(profile, "")
    if not email:
        print("Could not determine account email from Gmail profile", file=sys.stderr)
        return 2
    save_token(email, token)
    accounts = cfg.setdefault("accounts", [])
    if not any(isinstance(a, dict) and a.get("email") == email for a in accounts):
        accounts.append({"email": email})
        save_config(cfg)
    # Mark state as needing initial seed without notifications.
    st = load_state()
    acct = st.setdefault("accounts", {}).setdefault(email, {})
    acct["needs_initial_seed"] = True
    acct.pop("last_error", None)
    save_state(st)
    print(f"Authorized {email}")
    return 0


def cmd_auth_remove(args: argparse.Namespace) -> int:
    ensure_app_dir()
    cfg = load_config()
    email = args.email
    cfg["accounts"] = [a for a in cfg.get("accounts", []) if not (isinstance(a, dict) and a.get("email") == email)]
    save_config(cfg)
    delete_token(email)
    st = load_state()
    st.get("accounts", {}).pop(email, None)
    save_state(st)
    print(f"Removed {email}")
    return 0


def cmd_auth_list(args: argparse.Namespace) -> int:
    cfg = load_config()
    accounts = [a.get("email") for a in cfg.get("accounts", []) if isinstance(a, dict) and a.get("email")]
    for a in accounts:
        print(a)
    return 0


def _summon_panel(payload: dict[str, Any]) -> bool:
    try:
        import subprocess
        subprocess.Popen([
            "omarchy-shell", "shell", "summon", "shafayet.gmailer",
            json.dumps(payload, ensure_ascii=False),
        ])
        return True
    except Exception:
        return False


def cmd_notify_click(args: argparse.Namespace) -> int:
    """Handle a notification click.

    Important: this may run while the daemon is running. It must NOT overwrite the
    daemon's state.json. It only opens the panel on the clicked message or copies a
    detected verification code; it never changes read state.
    """
    ensure_app_dir()
    cfg = load_config()
    email = args.account
    msg_id = args.message_id
    if not email or not msg_id:
        _notify_error("Gmailer", "Missing notification target")
        return 2

    action = args.action if getattr(args, "action", "") in ("copy", "choose", "open") else ""
    codes: list[str] = []
    if action != "open":
        try:
            codes = codes_for_message(cfg, email, msg_id)
        except ApiError as e:
            _notify_error("Gmailer", f"Could not fetch email ({e.status})")
            return 1
        except NetworkError:
            _notify_error("Gmailer", "Could not fetch email (network error)")
            return 1
        except Exception:
            _notify_error("Gmailer", "Could not fetch email")
            return 1
        if not action:
            action = code_action_from_codes(codes)

    if action == "copy":
        if not codes:
            try:
                codes = codes_for_message(cfg, email, msg_id)
            except Exception:
                codes = []
        if len(codes) != 1:
            _notify_error("Gmailer", "Could not copy code to clipboard")
            return 1
        ok, err = copy_to_clipboard(codes[0])
        if not ok:
            _notify_error("Gmailer", "Could not copy code to clipboard")
            return 1
        _notify_info("Gmailer", "Verification code copied")
        return 0

    if action == "choose":
        # Ask the panel to show the code picker for this specific message.
        # The panel will fetch/copy via helper command and will not mark mail read.
        if not _summon_panel({"action": "choose_code", "account": email, "id": msg_id}):
            _notify_error("Gmailer", "Could not open Gmailer panel")
            return 1
        return 0

    # No code found: open the panel on this message without touching read state.
    if not _summon_panel({"action": "open_message", "account": email, "id": msg_id}):
        _notify_error("Gmailer", "Could not open Gmailer panel")
        return 1
    return 0


def _notify_send(summary: str, body: str, *, urgency: str = "normal") -> None:
    # Never pass email content here; callers pass fixed strings.
    try:
        import subprocess
        icon = str(Path(__file__).resolve().parent / "gmail-icon.svg")
        cmd = [
            "omarchy-notification-send",
            "--app-name", "Gmailer",
            "--image", icon,
            "-u", urgency,
            summary,
            body,
        ]
        subprocess.Popen(cmd)
    except Exception:
        pass


def _notify_info(summary: str, body: str) -> None:
    _notify_send(summary, body, urgency="normal")


def _notify_error(summary: str, body: str) -> None:
    _notify_send(summary, body, urgency="critical")


class AccountRuntime:
    def __init__(self, email: str):
        self.email = email
        self.status = "idle"  # idle|ok|auth_error|error|backoff
        self.error = ""
        self.backoff_until = 0.0
        self.backoff_seconds = 0.0
        self.history_id: str = ""
        self.messages: list[dict[str, Any]] = []
        self.unread_ids: set[str] = set()
        self.known_ids: set[str] = set()  # ids seen by this runtime (for notification suppression logic)
        self.seeded = False
        self.last_internal_date: str = ""
        self.messages_loaded = False  # False until first full hydration of unread messages

    def to_public(self) -> dict[str, Any]:
        count = len(self.messages)
        return {
            "email": self.email,
            "status": self.status,
            "error": self.error,
            "unreadCount": count,
            "unreadCountText": f"{count}+" if count >= MAX_MESSAGES else str(count),
            "hasMoreUnread": count >= MAX_MESSAGES,
            "messages": self.messages,
        }


def account_state(st: dict[str, Any], email: str) -> dict[str, Any]:
    accounts = st.setdefault("accounts", {})
    acct = accounts.setdefault(email, {})
    if not isinstance(acct, dict):
        acct = {}
        accounts[email] = acct
    acct.setdefault("historyId", "")
    acct.setdefault("knownIds", [])
    acct.setdefault("seeded", False)
    # lastNotifiedInternalDate is only set/advanced on successful polls.
    # Old state files may not have it; treat as unknown (do not synthesize a burst).
    if "lastNotifiedInternalDate" in acct and not isinstance(acct.get("lastNotifiedInternalDate"), str):
        acct["lastNotifiedInternalDate"] = str(acct.get("lastNotifiedInternalDate") or "")
    return acct


def persist_account_runtime(st: dict[str, Any], rt: AccountRuntime) -> None:
    acct = account_state(st, rt.email)
    acct["historyId"] = rt.history_id
    # Keep stored ID history bounded to the same 100-entry window as the list.
    # Sort for deterministic trimming (known_ids is a set, not time-ordered).
    known = sorted(rt.known_ids)
    if len(known) > MAX_MESSAGES:
        known = known[-MAX_MESSAGES:]
    acct["knownIds"] = known
    acct["seeded"] = rt.seeded
    # Only advance the notification watermark after a successful poll/sync.
    # Failed polls set status error/backoff and return without persisting.
    if rt.last_internal_date and rt.status not in ("backoff", "error", "auth_error"):
        acct["lastNotifiedInternalDate"] = rt.last_internal_date
    acct["lastStatus"] = rt.status
    if rt.error:
        acct["lastError"] = rt.error
    else:
        acct.pop("lastError", None)


def load_runtime_from_state(st: dict[str, Any], email: str) -> AccountRuntime:
    rt = AccountRuntime(email)
    acct = account_state(st, email)
    rt.history_id = str(acct.get("historyId") or "")
    known = acct.get("knownIds") or []
    if isinstance(known, list):
        rt.known_ids = {x for x in known if isinstance(x, str)}
    rt.seeded = bool(acct.get("seeded"))
    v = acct.get("lastNotifiedInternalDate")
    rt.last_internal_date = str(v) if isinstance(v, str) and v else ""
    return rt


def _internal_date_int(value: Any) -> int:
    try:
        return int(str(value))
    except Exception:
        return 0


def newest_internal_date(messages: list[dict[str, Any]]) -> str:
    newest = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        newest = max(newest, _internal_date_int(m.get("internalDate")))
    return str(newest) if newest > 0 else ""


def _advance_last_internal_date(rt: AccountRuntime, messages: list[dict[str, Any]]) -> None:
    newest = newest_internal_date(messages)
    if newest and _internal_date_int(newest) > _internal_date_int(rt.last_internal_date):
        rt.last_internal_date = newest


def should_notify_new_mail(acct_state: dict[str, Any], msg: dict[str, Any], *, initial_seed: bool) -> bool:
    """Decide whether a newly discovered unread message is genuinely new.

    Rules:
    - never notify for initial seed/backlog or already-known IDs
    - when a watermark exists, notify only for messages newer than the newest
      internalDate seen on the previous successful poll (prevents false
      notifications when a capped list shifts)
    - keep ID checks as an extra guard
    """
    if initial_seed:
        return False
    msg_id = msg.get("id", "") if isinstance(msg, dict) else ""
    if not isinstance(msg_id, str) or not msg_id:
        return False
    known = acct_state.get("knownIds") or []
    if isinstance(known, list) and msg_id in known:
        return False
    notified = acct_state.get("notifiedIds")
    if isinstance(notified, list) and msg_id in notified:
        return False
    if not acct_state.get("seeded"):
        return False

    watermark = acct_state.get("lastNotifiedInternalDate")
    if isinstance(watermark, str) and watermark:
        msg_internal = _internal_date_int((msg or {}).get("internalDate"))
        wm = _internal_date_int(watermark)
        # If watermark is known, only notify when we can prove this message is newer.
        if wm > 0 and (msg_internal <= 0 or msg_internal <= wm):
            return False
    return True


def mark_notified(st: dict[str, Any], email: str, msg_id: str) -> None:
    acct = account_state(st, email)
    n = acct.get("notifiedIds")
    if not isinstance(n, list):
        n = []
    if msg_id not in n:
        n.append(msg_id)
    if len(n) > MAX_MESSAGES:
        n = n[-MAX_MESSAGES:]
    acct["notifiedIds"] = n


def collect_new_ids(old_ids: set[str], new_ids: list[str]) -> list[str]:
    return [mid for mid in new_ids if mid not in old_ids]


def fetch_metadata_for_ids(cfg: dict[str, Any], email: str, ids: list[str],
                           existing: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Fetch metadata for unknown IDs concurrently, preserving order of ids."""
    pending = [mid for mid in ids if mid not in existing]
    if not pending:
        return {}
    workers = min(METADATA_WORKERS, len(pending))
    if workers <= 1:
        out = {}
        for mid in pending:
            msg = get_message_metadata(cfg, email, mid)
            if msg:
                out[mid] = msg
        return out
    from concurrent.futures import ThreadPoolExecutor
    cancel = getattr(_FETCH_LOCAL, "cancel", None)
    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for mid in pending:
            if cancel is not None and cancel.is_set():
                raise FetchCancelled()
            if cancel is None:
                futures.append((mid, pool.submit(get_message_metadata, cfg, email, mid)))
            else:
                futures.append((mid, pool.submit(_metadata_with_scope, cancel, cfg, email, mid)))
        for mid, fut in futures:
            msg = fut.result()
            if msg:
                out[mid] = msg
    return out


def _metadata_with_scope(cancel: threading.Event, cfg: dict[str, Any], email: str, mid: str) -> dict[str, Any]:
    with _fetch_scope(cancel):
        return get_message_metadata(cfg, email, mid)


def full_sync_account(cfg: dict[str, Any], st: dict[str, Any], rt: AccountRuntime,
                      suppress_notifications: bool = False) -> list[dict[str, Any]]:
    """Full resync. Returns list of newly discovered message dicts eligible for notification evaluation."""
    ids = list_message_ids(cfg, rt.email)
    old_ids = set(rt.unread_ids)
    # Reuse metadata for messages we already have; only fetch unknown IDs.
    existing = {m.get("id"): m for m in rt.messages if isinstance(m.get("id"), str)}
    fetched = fetch_metadata_for_ids(cfg, rt.email, ids, existing)
    messages: list[dict[str, Any]] = []
    for mid in ids:
        if mid in existing:
            messages.append(existing[mid])
        elif mid in fetched:
            messages.append(fetched[mid])
    def key(m: dict[str, Any]) -> int:
        try:
            return int(m.get("internalDate") or "0")
        except Exception:
            return 0
    messages.sort(key=key, reverse=True)
    rt.messages = messages
    rt.unread_ids = {m.get("id", "") for m in messages if m.get("id")}
    try:
        rt.history_id = gmail_profile_history_id(cfg, rt.email)
    except Exception:
        # keep old history id if profile fails; next poll may full sync again.
        pass

    acct = account_state(st, rt.email)
    initial_seed = bool(acct.get("needs_initial_seed")) or not bool(acct.get("seeded")) or suppress_notifications
    new_msgs = [m for m in messages if m.get("id") in collect_new_ids(old_ids, [m.get("id", "") for m in messages])]

    # Update known IDs.
    for m in messages:
        mid = m.get("id")
        if isinstance(mid, str) and mid:
            rt.known_ids.add(mid)

    # On initial seed, mark all currently unread as known/notified-suppressed by setting seeded and clearing flag.
    if initial_seed:
        acct["needs_initial_seed"] = False
        rt.seeded = True
        _advance_last_internal_date(rt, messages)
        # also mark as known to avoid repeats across restart edge cases
        for mid in rt.unread_ids:
            mark_notified(st, rt.email, mid)
        persist_account_runtime(st, rt)
        return []

    missing_watermark = not (isinstance(acct.get("lastNotifiedInternalDate"), str) and acct.get("lastNotifiedInternalDate"))

    rt.seeded = True
    eligible = []
    if not missing_watermark:
        for m in new_msgs:
            if should_notify_new_mail(acct, m, initial_seed=False):
                eligible.append(m)
    else:
        # Migration for old state files: do not emit a burst. Record watermark below.
        # Mark these IDs as notified/known-suppressed so they are never reconsidered.
        for m in new_msgs:
            mid = m.get("id", "")
            if isinstance(mid, str) and mid:
                mark_notified(st, rt.email, mid)

    _advance_last_internal_date(rt, messages)
    persist_account_runtime(st, rt)
    return eligible


def history_sync_account(cfg: dict[str, Any], st: dict[str, Any], rt: AccountRuntime) -> list[dict[str, Any]]:
    """Incremental sync using history.list. Falls back to full sync on expired/invalid history."""
    if not rt.history_id:
        return full_sync_account(cfg, st, rt)
    page_token = None
    changed = False
    new_history_id = rt.history_id
    try:
        while True:
            params: dict[str, Any] = {"startHistoryId": rt.history_id, "maxResults": 100}
            if page_token:
                params["pageToken"] = page_token
            resp = gmail_get_valid("GET", "/history", cfg, rt.email, params=params)
            if resp.get("historyId"):
                new_history_id = str(resp["historyId"])
            if resp.get("history"):
                changed = True
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        if new_history_id != rt.history_id:
            # History advanced; refetch unread IDs to be safe/correct.
            changed = True
    except ApiError as e:
        # historyId too old/invalid -> full resync
        msg = str(e.detail)
        if e.status == 404 or e.status == 400:
            return full_sync_account(cfg, st, rt)
        raise

    if not changed:
        # Still update history id if advanced.
        rt.history_id = new_history_id
        acct = account_state(st, rt.email)
        # First run/add should never notify backlog; but if we somehow weren't seeded, seed now via full sync result.
        if bool(acct.get("needs_initial_seed")) or not bool(acct.get("seeded")):
            return full_sync_account(cfg, st, rt)
        # Migration path for old state files: keep watermark in sync even on no-op polls.
        if not (isinstance(acct.get("lastNotifiedInternalDate"), str) and acct.get("lastNotifiedInternalDate")):
            _advance_last_internal_date(rt, rt.messages)
        persist_account_runtime(st, rt)
        return []

    # Changes happened; simplest correct approach is to re-fetch unread IDs (bounded) and diff.
    old_ids = set(rt.unread_ids)
    ids = list_message_ids(cfg, rt.email)
    # Fetch metadata only for messages we don't already have; keep existing objects for stable display.
    existing = {m.get("id"): m for m in rt.messages if isinstance(m.get("id"), str)}
    fetched = fetch_metadata_for_ids(cfg, rt.email, ids, existing)
    messages: list[dict[str, Any]] = []
    for mid in ids:
        if mid in existing:
            messages.append(existing[mid])
        elif mid in fetched:
            messages.append(fetched[mid])
    def key(m: dict[str, Any]) -> int:
        try:
            return int(m.get("internalDate") or "0")
        except Exception:
            return 0
    messages.sort(key=key, reverse=True)
    rt.messages = messages
    rt.unread_ids = {m.get("id", "") for m in messages if m.get("id")}
    rt.history_id = new_history_id

    acct = account_state(st, rt.email)
    initial_seed = bool(acct.get("needs_initial_seed")) or not bool(acct.get("seeded"))
    new_msgs = [m for m in messages if isinstance(m.get("id"), str) and m["id"] in collect_new_ids(old_ids, [m.get("id", "") for m in messages])]
    for m in messages:
        mid = m.get("id")
        if isinstance(mid, str) and mid:
            rt.known_ids.add(mid)

    if initial_seed:
        acct["needs_initial_seed"] = False
        rt.seeded = True
        _advance_last_internal_date(rt, messages)
        for mid in rt.unread_ids:
            mark_notified(st, rt.email, mid)
        persist_account_runtime(st, rt)
        return []

    missing_watermark = not (isinstance(acct.get("lastNotifiedInternalDate"), str) and acct.get("lastNotifiedInternalDate"))

    rt.seeded = True
    eligible = []
    if not missing_watermark:
        for m in new_msgs:
            if should_notify_new_mail(acct, m, initial_seed=False):
                eligible.append(m)
    else:
        for m in new_msgs:
            mid = m.get("id", "")
            if isinstance(mid, str) and mid:
                mark_notified(st, rt.email, mid)

    _advance_last_internal_date(rt, messages)
    persist_account_runtime(st, rt)
    return eligible


def gmail_open_url(email: str, msg_id: str) -> str:
    # authuser selects the right account; #all/<id> opens the message in Gmail.
    return "https://mail.google.com/mail/?authuser=" + urllib.parse.quote(email, safe="@.") + "#all/" + urllib.parse.quote(msg_id, safe="")


def mark_message_read(cfg: dict[str, Any], email: str, msg_id: str) -> None:
    gmail_get_valid("POST", f"/messages/{urllib.parse.quote(msg_id, safe='')}/modify", cfg, email,
                    data={"removeLabelIds": ["UNREAD"]})


def mark_messages_read(cfg: dict[str, Any], email: str, ids: list[str]) -> None:
    # batchModify supports up to 1000 ids.
    for i in range(0, len(ids), 1000):
        chunk = ids[i:i + 1000]
        if not chunk:
            continue
        gmail_get_valid("POST", "/messages/batchModify", cfg, email,
                        data={"ids": chunk, "removeLabelIds": ["UNREAD"]})


def mark_all_read_all_accounts(cfg: dict[str, Any], runtimes: dict[str, AccountRuntime]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for email, rt in runtimes.items():
        try:
            ids = list_message_ids(cfg, email, limit=None)
            if ids:
                mark_messages_read(cfg, email, ids)
            rt.messages = []
            rt.unread_ids = set()
            rt.status = "ok"
            rt.error = ""
            rt.backoff_until = 0
            rt.backoff_seconds = 0
            try:
                rt.history_id = gmail_profile_history_id(cfg, email)
            except Exception:
                pass
        except ApiError as e:
            errors[email] = f"API error {e.status}"
            rt.status = "auth_error" if e.status in (401, 403) else "error"
            rt.error = errors[email]
        except NetworkError:
            errors[email] = "Network error"
            rt.status = "error"
            rt.error = errors[email]
        except Exception:
            errors[email] = "Unexpected error"
            rt.status = "error"
            rt.error = errors[email]
    return errors


def format_api_error(e: ApiError) -> str:
    if e.status == 401:
        return "Authorization required"
    if e.status == 403:
        return "Gmail API access denied (403)"
    if e.status == 429:
        return "Rate limited (429)"
    if e.status >= 500:
        return f"Gmail server error ({e.status})"
    return f"API error ({e.status})"


def sync_one_account(cfg: dict[str, Any], st: dict[str, Any], rt: AccountRuntime) -> list[dict[str, Any]]:
    now = time.time()
    if rt.backoff_until and now < rt.backoff_until:
        return []
    try:
        # state.json persists only IDs/historyId, not message metadata. A fresh
        # runtime must hydrate the current unread list once (without notifying
        # about backlog) before incremental history polling can take over.
        # Otherwise a restart with no new history leaves the panel empty.
        if not rt.messages_loaded:
            new_msgs = full_sync_account(cfg, st, rt, suppress_notifications=True)
            rt.messages_loaded = True
        else:
            # Incremental history sync; falls back to full sync when history is
            # missing or expired. Avoids re-fetching metadata for every unread
            # message on every 10s poll, which wastes quota and delays previews.
            new_msgs = history_sync_account(cfg, st, rt)
        rt.status = "ok"
        rt.error = ""
        rt.backoff_until = 0
        rt.backoff_seconds = 0
        return new_msgs
    except ApiError as e:
        # Back off on 403/429; also 5xx.
        rt.error = format_api_error(e)
        rt.status = "auth_error" if e.status in (401,) else "error"
        if e.status in (403, 429, 500, 502, 503, 504):
            rt.backoff_seconds = min(max(30.0, rt.backoff_seconds * 2 if rt.backoff_seconds else 30.0), 300.0)
            rt.backoff_until = time.time() + rt.backoff_seconds
            rt.status = "backoff"
        return []
    except FetchCancelled:
        raise
    except NetworkError:
        rt.error = "Network error"
        rt.status = "backoff"
        rt.backoff_seconds = min(max(10.0, rt.backoff_seconds * 2 if rt.backoff_seconds else 10.0), 120.0)
        rt.backoff_until = time.time() + rt.backoff_seconds
        return []
    except Exception:
        rt.error = "Unexpected error"
        rt.status = "error"
        return []


def build_state_payload(runtimes: dict[str, AccountRuntime]) -> dict[str, Any]:
    accounts = [runtimes[k].to_public() for k in sorted(runtimes.keys())]
    total = 0
    any_more = False
    for k in runtimes:
        count = len(runtimes[k].messages)
        total += count
        if count >= MAX_MESSAGES:
            any_more = True
    return {
        "type": "state",
        "accounts": accounts,
        "totalUnread": total,
        "totalUnreadText": f"{total}+" if any_more else str(total),
        "hasMoreUnread": any_more,
    }


def configured_account_emails(cfg: dict[str, Any]) -> list[str]:
    out = []
    for a in cfg.get("accounts", []) or []:
        if isinstance(a, dict) and isinstance(a.get("email"), str) and a.get("email"):
            out.append(a["email"])
    # Deduplicate preserving order.
    seen = set()
    res = []
    for e in out:
        if e not in seen:
            seen.add(e)
            res.append(e)
    return res


def clone_runtime(rt: AccountRuntime) -> AccountRuntime:
    out = AccountRuntime(rt.email)
    out.status = rt.status
    out.error = rt.error
    out.backoff_until = rt.backoff_until
    out.backoff_seconds = rt.backoff_seconds
    out.history_id = rt.history_id
    out.messages = copy.deepcopy(rt.messages)
    out.unread_ids = set(rt.unread_ids)
    out.known_ids = set(rt.known_ids)
    out.seeded = rt.seeded
    out.last_internal_date = rt.last_internal_date
    out.messages_loaded = rt.messages_loaded
    return out


def daemon_loop() -> int:
    ensure_app_dir()
    cfg = load_config()
    st = load_state()

    runtimes: dict[str, AccountRuntime] = {}
    for email in configured_account_emails(cfg):
        runtimes[email] = load_runtime_from_state(st, email)

    # In-memory only: fetched preview bodies, never written to state or logged.
    body_cache: dict[tuple[str, str], dict[str, Any]] = {}
    # cache_key -> (generation, waiters); stale generations are replaced on refetch.
    body_inflight: dict[tuple[str, str], tuple[int, list[Any]]] = {}
    body_fetch_lock = threading.Lock()  # serialize body fetches in arrival order
    state_lock = threading.Lock()       # serialize state.json writes

    def write_state(snapshot: dict[str, Any], cancel: threading.Event | None = None) -> bool:
        with state_lock:
            if cancel is not None and cancel.is_set():
                return False
            save_state(snapshot)
            return True

    def cache_full_message(email: str, msg_id: str, msg: dict[str, Any]) -> None:
        ck = (email, msg_id)
        if ck not in body_cache:
            if len(body_cache) >= 60:
                body_cache.pop(next(iter(body_cache)))
            body_cache[ck] = msg

    emit({"type": "ready", "accounts": list(runtimes.keys())})
    emit(build_state_payload(runtimes))

    last_poll = 0.0
    current_poll_gen = 0
    active_poll: dict[str, Any] | None = None
    active_poll_thread: threading.Thread | None = None
    startup_notify_pending = startup_notify_enabled()
    poll_results: queue.Queue[dict[str, Any]] = queue.Queue()

    # Wake the main select loop when a background poll finishes.
    wake_r, wake_w = os.pipe()

    # Read raw bytes from stdin, not sys.stdin.readline(): select() watches the
    # OS fd, while Python's buffered text reader can swallow multiple lines in
    # one read. Those buffered lines would never trigger select again and their
    # requests (e.g. get_message_body) would hang indefinitely.
    in_fd = sys.stdin.fileno()
    sel = selectors.DefaultSelector()
    sel.register(in_fd, selectors.EVENT_READ)
    sel.register(wake_r, selectors.EVENT_READ)

    def reload_config_and_runtimes() -> None:
        nonlocal cfg
        cfg = load_config()
        emails = configured_account_emails(cfg)
        # add new
        for email in emails:
            if email not in runtimes:
                runtimes[email] = load_runtime_from_state(st, email)
                runtimes[email].seeded = bool(account_state(st, email).get("seeded"))
        # remove deleted
        for email in list(runtimes.keys()):
            if email not in emails:
                runtimes.pop(email, None)

    def cancel_active_fetches() -> None:
        nonlocal active_poll, last_poll
        cancel_all_fetches()
        active_poll = None
        # Schedule a fresh poll right away instead of waiting out the old interval.
        last_poll = 0.0

    def start_startup_notify(cfg_notify: dict[str, Any], notify_runtimes: dict[str, AccountRuntime]) -> None:
        nonlocal startup_notify_pending
        if not startup_notify_pending:
            return
        startup_notify_pending = False
        notify_snapshot = [(email, rt.status, list(rt.messages[:STARTUP_NOTIFY_LIMIT]))
                           for email, rt in sorted(notify_runtimes.items())]

        def startup_notify() -> None:
            gen, cancel = _begin_fetch()
            try:
                with _fetch_scope(cancel):
                    for email, status, messages in notify_snapshot:
                        if status != "ok":
                            continue
                        for m in messages:
                            if cancel.is_set():
                                return
                            mid = m.get("id")
                            if not isinstance(mid, str) or not mid:
                                continue
                            try:
                                msg = get_message_full(cfg_notify, email, mid)
                            except FetchCancelled:
                                return
                            except Exception:
                                msg = None
                            if cancel.is_set():
                                return
                            m_out = dict(m)
                            m_out["clickAction"] = code_action_from_codes(codes_from_full_message(msg))
                            emit({"type": "new_mail", "account": email, "message": m_out})
            finally:
                _end_fetch(gen)

        threading.Thread(target=startup_notify, name="gmailer-startup-notify", daemon=True).start()

    def poll_worker(gen: int, cancel: threading.Event, cfg_snap: dict[str, Any],
                    st_snap: dict[str, Any], rt_snap: dict[str, AccountRuntime]) -> None:
        try:
            with _fetch_scope(cancel):
                changed_any = False
                new_mail_events: list[dict[str, Any]] = []
                for email, rt in list(rt_snap.items()):
                    if cancel.is_set():
                        raise FetchCancelled()
                    before = (rt.status, rt.error, [m.get("id") for m in rt.messages])
                    new_msgs = sync_one_account(cfg_snap, st_snap, rt)
                    if cancel.is_set():
                        raise FetchCancelled()
                    after = (rt.status, rt.error, [m.get("id") for m in rt.messages])
                    if before != after or new_msgs:
                        changed_any = True
                    for m in new_msgs:
                        mid = m.get("id")
                        if isinstance(mid, str) and mid:
                            click_action = "open"
                            try:
                                codes, full = codes_and_full_message(cfg_snap, email, mid)
                                click_action = code_action_from_codes(codes)
                                # Reuse this fetch for the auto-preview instead of
                                # calling Gmail a second time for the same message.
                                if full is not None:
                                    cache_full_message(email, mid, full)
                            except FetchCancelled:
                                raise
                            except Exception:
                                click_action = "open"
                            if cancel.is_set():
                                raise FetchCancelled()
                            m_out = dict(m)
                            m_out["clickAction"] = click_action
                            mark_notified(st_snap, email, mid)
                            # Keep notifiedIds persisted, but never advance the watermark here.
                            persist_account_runtime(st_snap, rt)
                            changed_any = True
                            new_mail_events.append({"type": "new_mail", "account": email, "message": m_out})
                    # Persist runtime state (including lastNotifiedInternalDate) after each
                    # successful sync. Failed polls set error/backoff and never advance it.
                    if rt.status == "ok":
                        acct_before = dict(account_state(st_snap, email))
                        persist_account_runtime(st_snap, rt)
                        acct_after = account_state(st_snap, email)
                        if any(acct_before.get(k) != acct_after.get(k) for k in
                               ("historyId", "knownIds", "seeded", "lastNotifiedInternalDate", "lastStatus", "lastError")):
                            changed_any = True
                if cancel.is_set():
                    raise FetchCancelled()
                events: list[dict[str, Any]] = []
                if changed_any:
                    if not write_state(st_snap, cancel):
                        raise FetchCancelled()
                    events.append(build_state_payload(rt_snap))
                poll_results.put({"gen": gen, "st": st_snap, "runtimes": rt_snap,
                                  "cfg": cfg_snap, "events": new_mail_events + events})
                try:
                    os.write(wake_w, b"x")
                except OSError:
                    pass
        except FetchCancelled:
            pass
        except Exception:
            # A cancelled/failed poll must never break the command loop.
            if not cancel.is_set():
                eprint("poll failed")
        finally:
            _end_fetch(gen)

    def start_poll(full: bool = False) -> None:
        """Start a cancellable poll off the command loop.

        Individual polls never wait for stdin commands; pressing `r` (refetch)
        cancels the active poll and starts a fresh full sync immediately.
        """
        nonlocal last_poll, current_poll_gen, active_poll
        reload_config_and_runtimes()
        if active_poll is not None and active_poll["thread"].is_alive():
            if not full:
                return
            cancel_fetch(active_poll["gen"])
        gen, cancel = _begin_fetch()
        current_poll_gen = gen
        last_poll = time.time()
        cfg_snap = dict(cfg)
        st_snap = copy.deepcopy(st)
        rt_snap = {email: clone_runtime(rt) for email, rt in runtimes.items()}
        if full:
            # Explicit refetch forces a full resync (not incremental history)
            # and ignores any backoff from previous failures.
            for rt in rt_snap.values():
                rt.messages_loaded = False
                rt.backoff_until = 0.0
                rt.backoff_seconds = 0.0
        t = threading.Thread(target=poll_worker, args=(gen, cancel, cfg_snap, st_snap, rt_snap),
                             name="gmailer-poll", daemon=True)
        active_poll = {"gen": gen, "cancel": cancel, "thread": t}
        t.start()

    def apply_poll_results() -> None:
        nonlocal st, runtimes, last_poll, active_poll
        while True:
            try:
                res = poll_results.get_nowait()
            except queue.Empty:
                break
            if res["gen"] != current_poll_gen:
                continue
            st = res["st"]
            runtimes = res["runtimes"]
            last_poll = time.time()
            if active_poll is not None and active_poll["gen"] == res["gen"]:
                active_poll = None
            for ev in res["events"]:
                emit(ev)
            start_startup_notify(res["cfg"], runtimes)

    def emit_message_body(email: str, msg_id: str, msg: dict[str, Any], waiters: list[Any]) -> None:
        body_payload = {
            "type": "message_body",
            "account": email,
            "id": msg_id,
            "from": msg.get("from", ""),
            "to": msg.get("to", ""),
            "subject": msg.get("subject", ""),
            "date": msg.get("date", ""),
            "bodyText": msg.get("displayText", "") or msg.get("bodyText", "") or msg.get("snippet", ""),
            "bodyHtml": msg.get("displayHtml", ""),
            "hasImages": bool(msg.get("hasImages", False)),
            "attachments": msg.get("attachments", []) or [],
        }
        for rid in waiters:
            payload = dict(body_payload)
            payload["requestId"] = rid
            emit(payload)

    def start_message_body_fetch(email: str, msg_id: str, request_id: Any) -> None:
        # Fetch (and cache) full message text for the Gmail-style preview off the
        # command loop. Reading never changes labels/read state. Coalesce duplicate
        # requests for the same message while one is in flight.
        cache_key = (email, msg_id)
        cached = body_cache.get(cache_key)
        if cached is not None:
            emit_message_body(email, msg_id, cached, [request_id])
            return
        inflight = body_inflight.get(cache_key)
        if inflight is not None:
            inflight[1].append(request_id)
            return
        gen, cancel = _begin_fetch()
        body_inflight[cache_key] = (gen, [request_id])
        cfg_fetch = dict(cfg)

        def worker() -> None:
            try:
                with body_fetch_lock:
                    with _fetch_scope(cancel):
                        full = get_message_full(cfg_fetch, email, msg_id)
                if cancel.is_set():
                    return
                if full is None:
                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "Message not found"})
                    return
                entry = body_inflight.get(cache_key)
                waiters = entry[1] if entry is not None and entry[0] == gen else [request_id]
                cache_full_message(email, msg_id, full)
                emit_message_body(email, msg_id, full, waiters)
            except FetchCancelled:
                # If a refetch cleared body_inflight, the UI already reset and
                # will ignore this requestId. Otherwise report so it never hangs.
                entry = body_inflight.get(cache_key)
                waiters = entry[1] if entry is not None and entry[0] == gen else []
                for rid in waiters:
                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                          "requestId": rid, "message": "Cancelled"})
            except ApiError as e:
                if not cancel.is_set():
                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": format_api_error(e)})
            except NetworkError:
                if not cancel.is_set():
                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "Network error"})
            except Exception:
                if not cancel.is_set():
                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "Unexpected error"})
            finally:
                _end_fetch(gen)
                entry = body_inflight.get(cache_key)
                if entry is not None and entry[0] == gen:
                    body_inflight.pop(cache_key, None)

        threading.Thread(target=worker, name="gmailer-preview", daemon=True).start()

    def start_code_candidates_fetch(email: str, msg_id: str, request_id: Any) -> None:
        gen, cancel = _begin_fetch()
        cfg_fetch = dict(cfg)

        def worker() -> None:
            try:
                with _fetch_scope(cancel):
                    candidates = codes_for_message(cfg_fetch, email, msg_id)
                if not cancel.is_set():
                    emit({"type": "code_candidates", "account": email, "id": msg_id,
                          "requestId": request_id, "candidates": candidates})
            except FetchCancelled:
                pass
            except ApiError as e:
                if not cancel.is_set():
                    emit({"type": "code_candidates_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": format_api_error(e)})
            except NetworkError:
                if not cancel.is_set():
                    emit({"type": "code_candidates_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "Network error"})
            except Exception:
                if not cancel.is_set():
                    emit({"type": "code_candidates_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "Unexpected error"})
            finally:
                _end_fetch(gen)

        threading.Thread(target=worker, name="gmailer-code-lookup", daemon=True).start()

    def start_cancellable(name: str, work, error_type: str, error_message: str,
                          base: dict[str, Any]) -> None:
        """Run a network command off the stdin loop so `r` can always cancel it."""
        gen, cancel = _begin_fetch()

        def worker() -> None:
            try:
                with _fetch_scope(cancel):
                    events = work()
                if not cancel.is_set():
                    for ev in events:
                        emit(ev)
            except FetchCancelled:
                pass
            except ApiError as e:
                if not cancel.is_set():
                    emit(dict(base, type=error_type, message=format_api_error(e)))
            except NetworkError:
                if not cancel.is_set():
                    emit(dict(base, type=error_type, message="Network error"))
            except Exception:
                if not cancel.is_set():
                    emit(dict(base, type=error_type, message=error_message))
            finally:
                _end_fetch(gen)

        threading.Thread(target=worker, name=name, daemon=True).start()

    def shutdown() -> int:
        cancel_active_fetches()
        t = active_poll_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.8)
        write_state(st)
        sel.close()
        try:
            os.close(wake_r)
            os.close(wake_w)
        except OSError:
            pass
        return 0

    # Initial poll immediately (seed happens here, no notifications for backlog/add
    # due to state flags). It runs in the background so preview/refetch commands
    # are answered immediately instead of waiting behind slow Gmail API calls.
    start_poll(full=True)

    pending_bytes = b""
    while True:
        apply_poll_results()
        active_poll_thread = active_poll["thread"] if active_poll is not None else None

        # Drain every complete line already buffered before blocking on select.
        while b"\n" in pending_bytes:
            raw_line, pending_bytes = pending_bytes.split(b"\n", 1)
            raw = raw_line.strip()
            if not raw:
                continue
            try:
                cmd = json.loads(raw)
            except Exception:
                emit({"type": "error", "message": "invalid command"})
                continue
            if not isinstance(cmd, dict):
                emit({"type": "error", "message": "invalid command"})
                continue
            action = cmd.get("cmd")
            if action == "shutdown":
                return shutdown()
            elif action == "refetch" or action == "poll":
                cancel_active_fetches()
                body_cache.clear()
                body_inflight.clear()
                start_poll(full=True)
            elif action == "list_accounts":
                reload_config_and_runtimes()
                emit({"type": "accounts", "accounts": list(runtimes.keys())})
            elif action == "mark_read":
                cancel_active_fetches()
                email = cmd.get("account")
                msg_id = cmd.get("id")
                if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes:
                    try:
                        mark_message_read(cfg, email, msg_id)
                        rt = runtimes[email]
                        rt.messages = [m for m in rt.messages if m.get("id") != msg_id]
                        rt.unread_ids.discard(msg_id)
                        rt.status = "ok"
                        rt.error = ""
                        try:
                            rt.history_id = gmail_profile_history_id(cfg, email)
                        except Exception:
                            pass
                        persist_account_runtime(st, rt)
                        write_state(st)
                        emit(build_state_payload(runtimes))
                    except ApiError as e:
                        runtimes[email].status = "auth_error" if e.status == 401 else "error"
                        runtimes[email].error = format_api_error(e)
                        emit(build_state_payload(runtimes))
                    except NetworkError:
                        runtimes[email].status = "error"
                        runtimes[email].error = "Network error"
                        emit(build_state_payload(runtimes))
                else:
                    emit({"type": "error", "message": "unknown account or message"})
            elif action == "mark_all_read":
                cancel_active_fetches()
                reload_config_and_runtimes()
                errors = mark_all_read_all_accounts(cfg, runtimes)
                for email, rt in runtimes.items():
                    persist_account_runtime(st, rt)
                write_state(st)
                emit(build_state_payload(runtimes))
                if errors:
                    emit({"type": "info", "message": "Some accounts could not be fully marked read"})
            elif action == "open_mark_all_read":
                cancel_active_fetches()
                email = cmd.get("account")
                msg_id = cmd.get("id")
                if isinstance(email, str) and isinstance(msg_id, str):
                    emit({"type": "open_url", "url": gmail_open_url(email, msg_id)})
                    reload_config_and_runtimes()
                    errors = mark_all_read_all_accounts(cfg, runtimes)
                    for eaddr, rt in runtimes.items():
                        persist_account_runtime(st, rt)
                    write_state(st)
                    emit(build_state_payload(runtimes))
                    if errors:
                        emit({"type": "info", "message": "Opened message, but some accounts could not be fully marked read"})
            elif action == "copy_code":
                # optional: helper can compute candidates; UI also can. Kept for completeness.
                text = cmd.get("text") if isinstance(cmd.get("text"), str) else ""
                candidates = extract_code_candidates(text)
                emit({"type": "code_candidates", "candidates": candidates})
            elif action == "get_code_candidates":
                # Return code candidates for a specific message (reads full message body).
                email = cmd.get("account")
                msg_id = cmd.get("id")
                request_id = cmd.get("requestId")
                if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes:
                    start_code_candidates_fetch(email, msg_id, request_id)
                else:
                    emit({"type": "code_candidates_error", "account": email, "id": msg_id, "requestId": request_id, "message": "unknown account or message"})
            elif action == "get_message_body":
                email = cmd.get("account")
                msg_id = cmd.get("id")
                request_id = cmd.get("requestId")
                if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes:
                    start_message_body_fetch(email, msg_id, request_id)
                else:
                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "unknown account or message"})
            elif action == "load_images":
                # Opt-in body image loading for the selected message only.
                email = cmd.get("account")
                msg_id = cmd.get("id")
                request_id = cmd.get("requestId")
                try:
                    max_width = int(cmd.get("maxWidth", 0))
                except (TypeError, ValueError):
                    max_width = 0
                if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes:
                    cfg_fetch = dict(cfg)

                    def image_work() -> list[dict[str, Any]]:
                        payload = _full_message_payload(cfg_fetch, email, msg_id)
                        if payload is None:
                            return [{"type": "message_images_error", "account": email, "id": msg_id,
                                     "requestId": request_id, "message": "Message not found"}]
                        _cleanup_image_cache()
                        body_html = build_loaded_image_html(payload, email=email, msg_id=msg_id,
                                                            cfg=cfg_fetch, max_width=max_width)
                        return [{"type": "message_images", "account": email, "id": msg_id,
                                 "requestId": request_id, "bodyHtml": body_html}]

                    start_cancellable("gmailer-images", image_work, "message_images_error",
                                      "Could not load images",
                                      {"account": email, "id": msg_id, "requestId": request_id})
                else:
                    emit({"type": "message_images_error", "account": email, "id": msg_id,
                          "requestId": request_id, "message": "unknown account or message"})
            elif action == "open_attachment":
                email = cmd.get("account")
                msg_id = cmd.get("id")
                attachment = cmd.get("attachment") if isinstance(cmd.get("attachment"), dict) else {}
                request_id = cmd.get("requestId")
                download = bool(cmd.get("download"))
                open_external = bool(cmd.get("openExternal", True))
                if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes and isinstance(attachment, dict):
                    cfg_fetch = dict(cfg)

                    def attachment_work() -> list[dict[str, Any]]:
                        path_out = materialize_attachment(cfg_fetch, email, msg_id, attachment, download=download)
                        if download:
                            return [{"type": "attachment_saved", "account": email, "id": msg_id,
                                     "requestId": request_id, "path": path_out,
                                     "filename": attachment.get("filename", "")}]
                        return [{"type": "attachment_ready", "account": email, "id": msg_id,
                                 "requestId": request_id, "path": path_out,
                                 "filename": attachment.get("filename", ""),
                                 "mimeType": attachment.get("mimeType", ""),
                                 "attachmentId": attachment.get("attachmentId", ""),
                                 "partId": attachment.get("partId", ""),
                                 "openExternal": open_external}]

                    start_cancellable("gmailer-attachment", attachment_work, "attachment_error",
                                      "Could not open attachment",
                                      {"account": email, "id": msg_id, "requestId": request_id})
                else:
                    emit({"type": "attachment_error", "account": email, "id": msg_id, "requestId": request_id, "message": "unknown attachment"})
            else:
                emit({"type": "error", "message": "unknown command"})

        # Wake when next poll due.
        now = time.time()
        due = POLL_INTERVAL - (now - last_poll)
        if due <= 0 and (active_poll is None or not active_poll["thread"].is_alive()):
            start_poll(full=False)
            due = POLL_INTERVAL
        events = sel.select(timeout=min(0.5, max(0.0, due)))
        if events:
            for key, _ in events:
                if key.fileobj == in_fd:
                    chunk = os.read(in_fd, 65536)
                    if not chunk:
                        return shutdown()
                    pending_bytes += chunk
                elif key.fileobj == wake_r:
                    os.read(wake_r, 65536)

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="gmailer.py")
    sub = parser.add_subparsers(dest="top")

    auth = sub.add_parser("auth", help="Manage Gmail accounts/auth")
    auth_sub = auth.add_subparsers(dest="auth_cmd")

    setup = auth_sub.add_parser("setup", help="Save Google OAuth Desktop client credentials")
    setup.add_argument("--client-id")
    setup.add_argument("--client-secret")
    setup.set_defaults(func=cmd_auth_setup)

    add = auth_sub.add_parser("add", help="Authorize a Gmail account")
    add.set_defaults(func=cmd_auth_add)

    remove = auth_sub.add_parser("remove", help="Remove an authorized account")
    remove.add_argument("email")
    remove.set_defaults(func=cmd_auth_remove)

    ls = auth_sub.add_parser("list", help="List configured accounts")
    ls.set_defaults(func=cmd_auth_list)

    run = sub.add_parser("run", help="Run daemon (JSONL stdio)")
    run.set_defaults(func=lambda _a: daemon_loop())

    notify_click = sub.add_parser("notify-click", help="Handle notification click (internal)")
    notify_click.add_argument("account")
    notify_click.add_argument("message_id")
    notify_click.add_argument("action", nargs="?", default="")
    notify_click.set_defaults(func=cmd_notify_click)

    args = parser.parse_args(argv)
    if hasattr(args, "func"):
        return int(args.func(args))
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
