.pragma library

function safeText(value) {
  if (value === null || value === undefined) return "";
  var s = String(value);
  // Strip control chars that can be weird in single-line labels; keep plain text only.
  s = s.replace(/[\u0000-\u001F\u007F]/g, " ");
  return s;
}

function neutralText(value) {
  var s = safeText(value);
  // Notifications can render a safe subset of markup, so strip markup-shaped
  // content before it reaches them; email content is untrusted.
  s = s.replace(/<[^>]*>/g, " ");
  s = s.replace(/<[^>]*$/g, " ");
  s = s.replace(/[<>]/g, " ");
  s = s.replace(/&(?:[a-z][a-z0-9]*|#[0-9]+|#x[0-9a-f]+);/gi, " ");
  return s.replace(/[ \t]+/g, " ").trim();
}

function markdownSafe(value) {
  if (value === null || value === undefined) return "";
  var s = String(value).replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, "");
  s = s.replace(/\r\n?/g, "\n");
  // MarkdownText also accepts a subset of HTML and entities; email content is
  // untrusted, so strip raw markup and remote image syntax before rendering.
  s = s.replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, " ");
  s = s.replace(/<(script|style)\b[^>]*>[\s\S]*$/gi, " ");
  s = s.replace(/!\[[^\]]*\]\([^)]*\)/g, " ");
  s = s.replace(/<[^>]*>/g, " ");
  s = s.replace(/[<>]/g, " ");
  s = s.replace(/&(?:[a-z][a-z0-9]*|#[0-9]+|#x[0-9a-f]+);/gi, " ");
  return s;
}

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function linkifySafeHtml(s) {
  // s is already HTML-escaped; auto-link http(s) URLs like Gmail's plain text view.
  return s.replace(/\bhttps?:\/\/[^\s<>"']+/gi, function(url) {
    var trailing = "";
    var clean = url.replace(/[.,;:!?\]})]+$/, function(m) { trailing = m; return ""; });
    if (!/^https?:\/\//i.test(clean)) return url;
    return '<a href="' + clean + '">' + clean + '</a>' + trailing;
  });
}

function previewParagraphs(value) {
  // Return one safe rich-text paragraph per blank-line-separated block so the
  // QML preview can space paragraphs like Gmail without interpreting email
  // content as markup or Markdown.
  var raw = markdownSafe(value);
  raw = raw.split("\n").map(function(line) { return line.replace(/[ \t]+$/g, ""); }).join("\n");
  var blocks = raw.split(/\n[ \t]*\n+/);
  var out = [];
  for (var i = 0; i < blocks.length; i++) {
    var block = blocks[i].replace(/^\n+|\n+$/g, "").trim();
    if (!block) continue;
    out.push(linkifySafeHtml(escapeHtml(block).replace(/\n/g, "<br>")));
  }
  return out;
}

function senderName(fromValue) {
  var v = safeText(fromValue).trim();
  if (!v) return "Unknown sender";
  var m = v.match(/^(.*)<([^>]+)>$/);
  if (m) {
    var name = m[1].trim().replace(/^"|"$/g, "").replace(/^'|'$/g, "").trim();
    var addr = m[2].trim();
    return name || addr || v;
  }
  return v;
}

function senderAddress(fromValue) {
  var v = safeText(fromValue).trim();
  var m = v.match(/^(.*)<([^>]+)>$/);
  if (m) return m[2].trim();
  if (v.indexOf("@") >= 0) return v;
  return "";
}

function shortDate(dateValue, internalDate) {
  var v = safeText(dateValue).trim();
  if (v) {
    // Trim long RFC822 date for list display.
    // Example: Sat, 27 Dec 2026 10:23:45 +0000
    var parts = v.split(" ");
    if (parts.length >= 5) return parts.slice(0, 5).join(" ");
    return v;
  }
  if (internalDate) {
    var n = Number(internalDate);
    if (!isNaN(n) && n > 0) {
      var d = new Date(n);
      return Qt.formatDateTime(d, "ddd MMM d hh:mm");
    }
  }
  return "";
}

function accountLabel(email) {
  return safeText(email);
}

function avatarInitial(name) {
  var s = safeText(name).trim();
  var m = s.match(/[^\s"<>@]+/);
  if (!m) return "?";
  return m[0].charAt(0).toUpperCase();
}

function avatarColor(name) {
  var s = safeText(name);
  var hash = 0;
  for (var i = 0; i < s.length; i++) hash = (hash * 31 + s.charCodeAt(i)) % 360;
  return Qt.hsla(hash / 360, 0.48, 0.42, 1);
}

function groupedAccounts(accounts) {
  var out = [];
  if (!accounts) return out;
  for (var i = 0; i < accounts.length; i++) {
    var a = accounts[i] || {};
    out.push({
      email: safeText(a.email || ""),
      status: safeText(a.status || ""),
      error: safeText(a.error || ""),
      unreadCount: Number(a.unreadCount || 0),
      messages: a.messages || []
    });
  }
  return out;
}

function visibleMessages(accounts, selectedAccount, groupMode) {
  var grouped = groupedAccounts(accounts);
  var out = [];
  for (var i = 0; i < grouped.length; i++) {
    var a = grouped[i];
    if (groupMode === "single" && selectedAccount && a.email !== selectedAccount) continue;
    var msgs = a.messages || [];
    for (var j = 0; j < msgs.length; j++) {
      var m = msgs[j] || {};
      out.push({
        account: a.email,
        accountStatus: a.status,
        accountError: a.error,
        id: safeText(m.id || ""),
        threadId: safeText(m.threadId || ""),
        from: safeText(m.from || ""),
        fromName: senderName(m.from || ""),
        subject: safeText(m.subject || "(No subject)"),
        snippet: safeText(m.snippet || ""),
        date: safeText(m.date || ""),
        internalDate: safeText(m.internalDate || "")
      });
    }
  }
  out.sort(function(a, b) { return Number(b.internalDate || 0) - Number(a.internalDate || 0); });
  return out;
}

function findIndexById(messages, account, id) {
  for (var i = 0; i < messages.length; i++) {
    if (messages[i].account === account && messages[i].id === id) return i;
  }
  return -1;
}

function humanSize(bytes) {
  var n = Number(bytes || 0);
  if (!isFinite(n) || n <= 0) return "";
  var units = ["B", "KB", "MB", "GB"];
  var i = 0;
  while (n >= 1024 && i < units.length - 1) { n = n / 1024; i++; }
  var fixed = (i === 0) ? String(Math.round(n)) : (n >= 10 ? n.toFixed(0) : n.toFixed(1));
  return fixed + " " + units[i];
}
