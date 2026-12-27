#!/usr/bin/env python3
"""Gmailer helper: OAuth + Gmail polling + commands over JSON lines.

Stdlib only. No network calls are made by QML; this process owns all Gmail I/O.

Protocol (stdin/stdout, one JSON object per line):
  stdin commands:
    {"cmd":"poll"}                     # force poll now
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
    {"type":"info","message":"..."}
    {"type":"error","message":"..."}

Security: never log tokens, bodies, or codes. Email content is treated as untrusted by UI.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import selectors
import socket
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


def eprint(msg: str) -> None:
    # stderr is for diagnostics; never include secrets/mail bodies/codes.
    print(msg, file=sys.stderr, flush=True)


def emit(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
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
    tmp = path.with_suffix(path.suffix + ".tmp")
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


def _html_to_preview_rich_text(html: str) -> str:
    """Convert untrusted email HTML into a minimal, safe Qt rich-text subset.

    Keeps bold/italic/underline/strike, monospace, relative font sizes and
    http(s) link labels close to the original HTML, while dropping scripts,
    styles, images and all other markup. Line breaks match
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
                return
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


def extract_preview_html(payload: dict[str, Any]) -> str:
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
            parts.append(_html_to_preview_rich_text(decode_base64url(data)))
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
                parts.append(_html_to_preview_rich_text(text))
    return "<br /><br />".join(p for p in parts if p.strip())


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
        "attachments": attachments,
    }


def codes_for_message(cfg: dict[str, Any], email: str, msg_id: str) -> list[str]:
    msg = get_message_full(cfg, email, msg_id)
    if not msg:
        return []
    haystack = (msg.get("subject") or "") + "\n" + (msg.get("bodyText") or "")
    # Fallback to snippet only if body extraction yielded nothing at all.
    if not (msg.get("bodyText") or "").strip():
        haystack = (msg.get("subject") or "") + "\n" + (msg.get("snippet") or "")
    return extract_code_candidates(haystack)


def code_action_from_codes(codes: list[str]) -> str:
    if len(codes) == 1:
        return "copy"
    if len(codes) > 1:
        return "choose"
    return "mark_read"


def code_action_for_message(cfg: dict[str, Any], email: str, msg_id: str) -> str:
    """Return 'copy', 'choose', or 'mark_read' for a message. On failure, raises."""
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


def cmd_notify_click(args: argparse.Namespace) -> int:
    """Handle a notification click.

    Important: this may run while the daemon is running. It must NOT overwrite the
    daemon's state.json. It only performs Gmail API actions and local clipboard copy,
    then emits desktop notifications for user feedback.
    """
    ensure_app_dir()
    cfg = load_config()
    email = args.account
    msg_id = args.message_id
    if not email or not msg_id:
        _notify_error("Gmailer", "Missing notification target")
        return 2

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

    action = code_action_from_codes(codes)

    if action == "copy":
        ok, err = copy_to_clipboard(codes[0])
        if not ok:
            _notify_error("Gmailer", "Could not copy code to clipboard")
            return 1
        _notify_info("Gmailer", "Verification code copied")
        return 0

    if action == "choose":
        # Ask the panel to show the code picker for this specific message.
        # The panel will fetch/copy via helper command and will not mark mail read.
        try:
            import subprocess
            subprocess_args = [
                "omarchy-shell", "shell", "summon", "shafayet.gmailer",
                json.dumps({"action": "choose_code", "account": email, "id": msg_id}, ensure_ascii=False),
            ]
            subprocess.Popen(subprocess_args)
        except Exception:
            _notify_error("Gmailer", "Could not open Gmailer panel")
            return 1
        return 0

    # no code -> mark all unread (all accounts) read, same filter as existing mark-all-read.
    errors = mark_all_read_for_all_accounts_standalone(cfg)
    if errors:
        _notify_error("Gmailer", "Could not mark all mail as read")
        return 1
    _notify_info("Gmailer", "Marked all unread mail as read")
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


def full_sync_account(cfg: dict[str, Any], st: dict[str, Any], rt: AccountRuntime) -> list[dict[str, Any]]:
    """Full resync. Returns list of newly discovered message dicts eligible for notification evaluation."""
    ids = list_message_ids(cfg, rt.email)
    old_ids = set(rt.unread_ids)
    # Reuse metadata for messages we already have; only fetch unknown IDs.
    existing = {m.get("id"): m for m in rt.messages if isinstance(m.get("id"), str)}
    messages: list[dict[str, Any]] = []
    for mid in ids:
        if mid in existing:
            messages.append(existing[mid])
        else:
            msg = get_message_metadata(cfg, rt.email, mid)
            if msg:
                messages.append(msg)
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
    initial_seed = bool(acct.get("needs_initial_seed")) or not bool(acct.get("seeded"))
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
    messages: list[dict[str, Any]] = []
    for mid in ids:
        if mid in existing:
            messages.append(existing[mid])
        else:
            msg = get_message_metadata(cfg, rt.email, mid)
            if msg:
                messages.append(msg)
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
        # Always reconcile the unread ID list (source of truth) so messages
        # marked unread/read in Gmail show up/disappear within the next poll.
        new_msgs = full_sync_account(cfg, st, rt)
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


def daemon_loop() -> int:
    ensure_app_dir()
    cfg = load_config()
    st = load_state()

    runtimes: dict[str, AccountRuntime] = {}
    for email in configured_account_emails(cfg):
        runtimes[email] = load_runtime_from_state(st, email)

    # In-memory only: fetched preview bodies, never written to state or logged.
    body_cache: dict[tuple[str, str], dict[str, Any]] = {}

    emit({"type": "ready", "accounts": list(runtimes.keys())})
    emit(build_state_payload(runtimes))

    last_poll = 0.0
    sel = selectors.DefaultSelector()
    sel.register(sys.stdin, selectors.EVENT_READ)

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

    def do_poll(force: bool = False) -> None:
        nonlocal last_poll, st
        reload_config_and_runtimes()
        now = time.time()
        if not force and (now - last_poll) < POLL_INTERVAL:
            return
        last_poll = now
        changed_any = False
        for email, rt in list(runtimes.items()):
            before = (rt.status, rt.error, [m.get("id") for m in rt.messages])
            new_msgs = sync_one_account(cfg, st, rt)
            after = (rt.status, rt.error, [m.get("id") for m in rt.messages])
            if before != after or new_msgs:
                changed_any = True
            for m in new_msgs:
                mid = m.get("id")
                if isinstance(mid, str) and mid:
                    click_action = "mark_read"
                    try:
                        click_action = code_action_for_message(cfg, email, mid)
                    except Exception:
                        click_action = "mark_read"
                    m_out = dict(m)
                    m_out["clickAction"] = click_action
                    mark_notified(st, email, mid)
                    # Keep notifiedIds persisted, but never advance the watermark here.
                    persist_account_runtime(st, rt)
                    emit({"type": "new_mail", "account": email, "message": m_out})
            # Persist runtime state (including lastNotifiedInternalDate) after each
            # successful sync. Failed polls set error/backoff and never advance it.
            if rt.status == "ok":
                acct_before = dict(account_state(st, email))
                persist_account_runtime(st, rt)
                acct_after = account_state(st, email)
                if any(acct_before.get(k) != acct_after.get(k) for k in
                       ("historyId", "knownIds", "seeded", "lastNotifiedInternalDate", "lastStatus", "lastError")):
                    changed_any = True
        if changed_any:
            save_state(st)
            emit(build_state_payload(runtimes))

    # Initial poll immediately (seed happens here, no notifications for backlog/add due to state flags).
    do_poll(force=True)

    pending_line = ""
    while True:
        timeout = 0.5
        # Wake when next poll due.
        now = time.time()
        due = max(0.0, POLL_INTERVAL - (now - last_poll))
        timeout = min(timeout, due)
        events = sel.select(timeout=timeout)
        if events:
            for key, _ in events:
                if key.fileobj is sys.stdin:
                    chunk = sys.stdin.readline()
                    if chunk == "":
                        return 0
                    pending_line = chunk.strip()
                    if not pending_line:
                        pending_line = ""
                        continue
                    try:
                        cmd = json.loads(pending_line)
                    except Exception:
                        emit({"type": "error", "message": "invalid command"})
                        continue
                    if not isinstance(cmd, dict):
                        emit({"type": "error", "message": "invalid command"})
                        continue
                    action = cmd.get("cmd")
                    if action == "shutdown":
                        save_state(st)
                        return 0
                    elif action == "poll":
                        do_poll(force=True)
                    elif action == "list_accounts":
                        reload_config_and_runtimes()
                        emit({"type": "accounts", "accounts": list(runtimes.keys())})
                    elif action == "mark_read":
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
                                save_state(st)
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
                        reload_config_and_runtimes()
                        errors = mark_all_read_all_accounts(cfg, runtimes)
                        for email, rt in runtimes.items():
                            persist_account_runtime(st, rt)
                        save_state(st)
                        emit(build_state_payload(runtimes))
                        if errors:
                            emit({"type": "info", "message": "Some accounts could not be fully marked read"})
                    elif action == "open_mark_all_read":
                        email = cmd.get("account")
                        msg_id = cmd.get("id")
                        if isinstance(email, str) and isinstance(msg_id, str):
                            emit({"type": "open_url", "url": gmail_open_url(email, msg_id)})
                        reload_config_and_runtimes()
                        errors = mark_all_read_all_accounts(cfg, runtimes)
                        for eaddr, rt in runtimes.items():
                            persist_account_runtime(st, rt)
                        save_state(st)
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
                            try:
                                candidates = codes_for_message(cfg, email, msg_id)
                                emit({"type": "code_candidates", "account": email, "id": msg_id, "requestId": request_id, "candidates": candidates})
                            except ApiError as e:
                                emit({"type": "code_candidates_error", "account": email, "id": msg_id, "requestId": request_id, "message": format_api_error(e)})
                            except NetworkError:
                                emit({"type": "code_candidates_error", "account": email, "id": msg_id, "requestId": request_id, "message": "Network error"})
                            except Exception:
                                emit({"type": "code_candidates_error", "account": email, "id": msg_id, "requestId": request_id, "message": "Unexpected error"})
                        else:
                            emit({"type": "code_candidates_error", "account": email, "id": msg_id, "requestId": request_id, "message": "unknown account or message"})
                    elif action == "get_message_body":
                        # Fetch (and cache) full message text for the Gmail-style preview.
                        # Reading never changes labels/read state.
                        email = cmd.get("account")
                        msg_id = cmd.get("id")
                        request_id = cmd.get("requestId")
                        if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes:
                            cache_key = (email, msg_id)
                            msg = body_cache.get(cache_key)
                            if msg is None:
                                try:
                                    msg = get_message_full(cfg, email, msg_id)
                                except ApiError as e:
                                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                                          "requestId": request_id, "message": format_api_error(e)})
                                    continue
                                except NetworkError:
                                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                                          "requestId": request_id, "message": "Network error"})
                                    continue
                                except Exception:
                                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                                          "requestId": request_id, "message": "Unexpected error"})
                                    continue
                                if msg is None:
                                    emit({"type": "message_body_error", "account": email, "id": msg_id,
                                          "requestId": request_id, "message": "Message not found"})
                                    continue
                                if len(body_cache) >= 60:
                                    body_cache.pop(next(iter(body_cache)))
                                body_cache[cache_key] = msg
                            emit({
                                "type": "message_body",
                                "account": email,
                                "id": msg_id,
                                "requestId": request_id,
                                "from": msg.get("from", ""),
                                "to": msg.get("to", ""),
                                "subject": msg.get("subject", ""),
                                "date": msg.get("date", ""),
                                "bodyText": msg.get("displayText", "") or msg.get("bodyText", "") or msg.get("snippet", ""),
                                "bodyHtml": msg.get("displayHtml", ""),
                                "attachments": msg.get("attachments", []) or [],
                            })
                        else:
                            emit({"type": "message_body_error", "account": email, "id": msg_id,
                                  "requestId": request_id, "message": "unknown account or message"})
                    elif action == "open_attachment":
                        email = cmd.get("account")
                        msg_id = cmd.get("id")
                        attachment = cmd.get("attachment") if isinstance(cmd.get("attachment"), dict) else {}
                        request_id = cmd.get("requestId")
                        download = bool(cmd.get("download"))
                        open_external = bool(cmd.get("openExternal", True))
                        if isinstance(email, str) and isinstance(msg_id, str) and email in runtimes and isinstance(attachment, dict):
                            try:
                                path_out = materialize_attachment(cfg, email, msg_id, attachment, download=download)
                                if download:
                                    emit({"type": "attachment_saved", "account": email, "id": msg_id, "requestId": request_id, "path": path_out, "filename": attachment.get("filename", "")})
                                else:
                                    emit({"type": "attachment_ready", "account": email, "id": msg_id, "requestId": request_id, "path": path_out, "filename": attachment.get("filename", ""), "mimeType": attachment.get("mimeType", ""), "attachmentId": attachment.get("attachmentId", ""), "partId": attachment.get("partId", ""), "openExternal": open_external})
                            except ApiError as e:
                                emit({"type": "attachment_error", "account": email, "id": msg_id, "requestId": request_id, "message": format_api_error(e)})
                            except NetworkError:
                                emit({"type": "attachment_error", "account": email, "id": msg_id, "requestId": request_id, "message": "Network error"})
                            except Exception:
                                emit({"type": "attachment_error", "account": email, "id": msg_id, "requestId": request_id, "message": "Could not open attachment"})
                        else:
                            emit({"type": "attachment_error", "account": email, "id": msg_id, "requestId": request_id, "message": "unknown attachment"})
                    else:
                        emit({"type": "error", "message": "unknown command"})
        else:
            # timeout -> poll if due
            if time.time() - last_poll >= POLL_INTERVAL:
                do_poll(force=True)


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
    notify_click.set_defaults(func=cmd_notify_click)

    args = parser.parse_args(argv)
    if hasattr(args, "func"):
        return int(args.func(args))
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
