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
