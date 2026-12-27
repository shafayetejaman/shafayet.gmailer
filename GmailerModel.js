.pragma library

function safeText(value) {
  if (value === null || value === undefined) return "";
  var s = String(value);
  // Strip control chars that can be weird in single-line labels; keep plain text only.
  s = s.replace(/[\u0000-\u001F\u007F]/g, " ");
  return s;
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

function extractCodeCandidates(text) {
  var src = safeText(text);
  if (!src) return [];
  var lowered = src.toLowerCase();
  var keywords = ["code", "otp", "verification", "passcode", "one-time", "one time", "security code", "login code"];
  var hasKeyword = false;
  for (var k = 0; k < keywords.length; k++) {
    if (lowered.indexOf(keywords[k]) >= 0) { hasKeyword = true; break; }
  }
  if (!hasKeyword) return [];

  var re = /(^|[^\d$+])(\d{4}[- ]\d{4}|\d{3}[- ]\d{3}|\d{2}[- ]\d{4}|\d{4}[- ]\d{2}|\d{3}[- ]\d{2}|\d{2}[- ]\d{3}|\d{4,8})(?![\d%])/g;
  var out = [];
  var seen = {};
  var m;
  while ((m = re.exec(src)) !== null) {
    var raw = m[2];
    var digits = raw.replace(/[- ]/g, "");
    if (digits.length < 4 || digits.length > 8) continue;
    var start = m.index + m[1].length;
    var end = start + raw.length;
    var before = src.substring(Math.max(0, start - 24), start);
    var after = src.substring(end, Math.min(src.length, end + 24));
    var context = (before + " " + after).toLowerCase();

    if (before.slice(-1) === "$" || before.slice(-1) === "€" || before.slice(-1) === "£") continue;
    if (after.slice(0, 1) === "%") continue;
    if (before.slice(-1) === "." || before.slice(-1) === ",") continue;

    var phoneMarkers = ["tel", "phone", "call", "+", "fax"];
    var phoneLike = false;
    for (var p = 0; p < phoneMarkers.length; p++) {
      if (context.indexOf(phoneMarkers[p]) >= 0) { phoneLike = true; break; }
    }
    if (phoneLike) continue;

    if (digits.length === 4) {
      var year = Number(digits);
      if (year >= 1900 && year <= 2099) {
        var near = (src.substring(Math.max(0, start - 16), start) + " " + src.substring(end, Math.min(src.length, end + 16))).toLowerCase();
        if (!/(\b(code|otp|pin|passcode|verification|is)\b|:)/.test(near)) continue;
        var beforeLower = src.substring(Math.max(0, start - 20), start).toLowerCase();
        if (/(\b(in|since|year|copyright)\b\s*|©\s*)$/.test(beforeLower)) continue;
      }
    }

    // proximity to keywords
    var nearest = 99999;
    for (var ki = 0; ki < keywords.length; ki++) {
      var pos = lowered.indexOf(keywords[ki]);
      while (pos >= 0) {
        var dist = Math.min(Math.abs(start - pos), Math.abs(pos - end));
        if (dist < nearest) nearest = dist;
        pos = lowered.indexOf(keywords[ki], pos + 1);
      }
    }
    if (nearest > 120) continue;

    if (!seen[digits]) {
      seen[digits] = true;
      out.push(digits);
    }
  }
  return out;
}
