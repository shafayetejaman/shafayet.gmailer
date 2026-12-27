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

function decodeHtmlEntities(s) {
  var named = {
    "&nbsp;": " ", "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"',
    "&apos;": "'", "&#39;": "'", "&mdash;": "\u2014", "&ndash;": "\u2013",
    "&hellip;": "\u2026", "&copy;": "\u00A9", "&reg;": "\u00AE"
  };
  for (var k in named) s = s.split(k).join(named[k]);
  s = s.replace(/&#x([0-9a-f]+);/gi, function(m, hex) {
    var cp = parseInt(hex, 16);
    return (isFinite(cp) && cp >= 0 && cp <= 0x10FFFF) ? String.fromCodePoint(cp) : " ";
  });
  return s.replace(/&#([0-9]+);/g, function(m, dec) {
    var cp = parseInt(dec, 10);
    return (isFinite(cp) && cp >= 0 && cp <= 0x10FFFF) ? String.fromCodePoint(cp) : " ";
  });
}

function escapeHtml(value) {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function safeMarkdownUrl(dest) {
  var d = String(dest || "").trim();
  if (d.charAt(0) === "<" && d.charAt(d.length - 1) === ">") d = d.slice(1, -1).trim();
  return /^https?:\/\//i.test(d) ? d : "";
}

function markdownSafe(value) {
  if (value === null || value === undefined) return "";
  var s = String(value).replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, "");
  s = s.replace(/\r\n?/g, "\n");
  // Email content is untrusted: strip raw HTML, comments and Markdown images
  // (which can load remote resources) before building safe rich text.
  var blockTags = "(script|style|noscript|head|iframe|object|embed)";
  s = s.replace(/<!--[\s\S]*?-->/g, " ");
  s = s.replace(new RegExp("<" + blockTags + "\\b[^>]*>[\\s\\S]*?<\\/\\1\\s*>", "gi"), " ");
  s = s.replace(new RegExp("<" + blockTags + "\\b[^>]*>[\\s\\S]*$", "gi"), " ");
  // Match real HTML tags only, so math/code like "if (a <b && c > d)" survives.
  s = s.replace(/<\/?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[a-zA-Z_:][a-zA-Z0-9_:.-]*(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*\s*\/?>/g, " ");
  // Strip Markdown image syntax (remote tracking pixels); keep the alt text.
  s = s.replace(/!\[([^\]]*)\]\((?:<[^>]*>|[^)\s]*)(?:\s+["'][^"']*["'])?\s*\)/g, "$1");
  s = s.replace(/!\[([^\]]*)\]/g, "$1");
  // Inline links: allow http(s) destinations only; otherwise show the label as plain text.
  s = s.replace(/\[([^\]]*)\]\(\s*(<[^>]*>|(?:[^()\s]|\([^()\s]*\))*)(?:\s+["'][^"']*["'])?\s*\)/g, function(m, label, dest) {
    var href = safeMarkdownUrl(dest);
    return href ? ("[" + label + "](" + href + ")") : label;
  });
  // Angle-bracket autolinks: drop the brackets and non-http(s) schemes.
  s = s.replace(/<([a-zA-Z][a-zA-Z0-9+.-]*:[^<>]*)>/g, "$1");
  // Reference-style link definitions: drop non-http(s) destinations.
  s = s.replace(/^([ \t]{0,3}\[[^\]]+\]:[ \t]*)(<[^>]*>|\S+)[ \t]*$/gm, function(m, prefix, dest) {
    return safeMarkdownUrl(dest) ? m : "";
  });
  // Decode entities now; escapeHtml() will re-escape them safely for rich text.
  return decodeHtmlEntities(s);
}

function formatInlineMarkdown(s) {
  // s is already HTML-escaped. Use stashed tokens so URLs inside generated
  // anchors and code spans are never re-parsed by later inline rules.
  var tokens = [];
  function stash(html) { tokens.push(html); return "\u0001" + (tokens.length - 1) + "\u0002"; }

  s = s.replace(/`([^`\n]+)`/g, function(m, code) {
    return stash('<span style="font-family:monospace;">' + code + "</span>");
  });
  s = s.replace(/\[([^\]]*)\]\(\s*(<[^>]*>|(?:[^()\s]|\([^()\s]*\))*)\s*\)/g, function(m, label, dest) {
    var href = safeMarkdownUrl(dest);
    if (!href) return label;
    return stash('<a href="' + href.replace(/"/g, "&quot;") + '">' + formatInlineMarkdown(label) + "</a>");
  });
  // Bare URLs in plain text: keep them clickable but show only the host,
  // so long hrefs don't clutter the preview like raw links.
  s = s.replace(/\bhttps?:\/\/[^\s<>"']+/gi, function(url) {
    var clean = url.replace(/[.,;:!?\]})]+$/, "");
    if (!clean) return url;
    var host = clean.replace(/^https?:\/\//i, "").split(/[/?#]/, 1)[0].replace(/^www\./i, "");
    return '<a href="' + clean.replace(/"/g, "&quot;") + '">' + (host || "Link") + "</a>" + url.slice(clean.length);
  });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<b>$1</b>")
       .replace(/__([^_\n]+)__/g, "<b>$1</b>")
       .replace(/\*([^*\n][^*]*?)\*/g, "<i>$1</i>")
       .replace(/(^|[^\w])_([^_\n][^_]*?)_(?!\w)/g, "$1<i>$2</i>")
       .replace(/~~([^~\n]+)~~/g, "<s>$1</s>");
  return s.replace(/\u0001(\d+)\u0002/g, function(m, idx) { return tokens[Number(idx)] || ""; });
}

function formatMarkdownLine(line) {
  var s = line.replace(/[ \t]+$/g, "");
  if (!s.trim()) return "";
  var m;
  if ((m = s.match(/^\s*(#{1,6})\s+(.+)$/))) {
    return "<b>" + formatInlineMarkdown(escapeHtml(m[2])) + "</b>";
  }
  if (/^\s*(?:[-*_]\s*){3,}$/.test(s)) return "<hr />";
  if ((m = s.match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/))) {
    var indent = Math.floor(m[1].replace(/\t/g, "  ").length / 2);
    var pad = Array(indent + 1).join("&nbsp;&nbsp;");
    var bullet = /^\d/.test(m[2]) ? (m[2] + "&nbsp;") : "\u2022&nbsp;";
    return pad + bullet + formatInlineMarkdown(escapeHtml(m[3]));
  }
  if ((m = s.match(/^\s*>\s?(.*)$/))) {
    return "&nbsp;&nbsp;&nbsp;&nbsp;" + formatInlineMarkdown(escapeHtml(m[1]));
  }
  return formatInlineMarkdown(escapeHtml(s));
}

function previewRichText(value) {
  var raw = markdownSafe(value);
  // Cap runs of blank lines at 2 empty lines (3 newlines).
  raw = raw.replace(/\n[ \t]*\n(?:[ \t]*\n)+/g, "\n\n\n");
  var lines = raw.split("\n").map(function(l) { return l.replace(/[ \t]+$/g, ""); });
  var out = [];
  var inCode = false;
  for (var i = 0; i < lines.length; i++) {
    var line = lines[i];
    if (/^\s*```/.test(line)) {
      inCode = !inCode;
      continue;
    }
    if (inCode) {
      out.push(line ? ('<span style="font-family:monospace;">' + escapeHtml(line) + "</span>") : "");
    } else {
      out.push(formatMarkdownLine(line));
    }
  }
  // One <br /> per source line keeps HTML-like line breaks; blank lines add
  // only one empty line each, with no paragraph margins.
  return out.join("<br />");
}

function safeImageSrc(value, imageCacheDir) {
  // Only local files directly inside the gmailer image cache are allowed.
  var raw = String(value || "").trim();
  var base = String(imageCacheDir || "").replace(/\/+$/, "");
  if (!base || !/^file:\/\//i.test(raw) || /[\u0000-\u001F\u007F?#]/.test(raw)) return "";
  var pathPart = raw.slice(7);
  if (pathPart.charAt(0) !== "/") return "";
  var decoded;
  try { decoded = decodeURIComponent(pathPart); } catch (e) { return ""; }
  var decodedBase = base;
  try { decodedBase = decodeURIComponent(base); } catch (e) {}
  var prefix = decodedBase.replace(/\/+$/, "") + "/";
  if (decoded.indexOf(prefix) !== 0 && decoded.indexOf(base + "/") !== 0) return "";
  var name = decoded.slice(decoded.indexOf(prefix) === 0 ? prefix.length : base.length + 1);
  if (!/^[A-Za-z0-9._-]{1,80}$/.test(name) || name.indexOf("..") >= 0) return "";
  if (!/\.(?:png|jpe?g|gif|webp)$/i.test(name)) return "";
  return raw.replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function safeImageDimension(value) {
  var m = String(value || "").match(/^(\d+)$/);
  if (!m) return 0;
  var n = Number(m[1]);
  return (n > 0 && n <= 4000) ? n : 0;
}

function sanitizePreviewHtml(value, maxSize, imageCacheDir) {
  // Final allowlist pass over the sanitized rich text from the Python side.
  if (value === null || value === undefined) return "";
  var cap = Number(maxSize);
  if (!isFinite(cap) || cap < 10) cap = 20;
  cap = Math.min(20, Math.round(cap));
  var s = String(value).replace(/[\u0000-\u0008\u000B\u000C\u000E-\u001F\u007F]/g, "");
  var out = [];
  var stack = [];
  var known = { b: "b", strong: "b", i: "i", em: "i", u: "u", ins: "u", s: "s", del: "s", strike: "s", span: "span", a: "a", br: "br", hr: "hr", img: "img" };
  var re = /<(\/?)([a-zA-Z][a-zA-Z0-9-]*)([^>]*)>|(&(?:[a-z][a-z0-9]*|#[0-9]+|#x[0-9a-f]+);)/gi;
  var last = 0, m;

  function plainText(chunk) {
    chunk = chunk.replace(/&(?!(?:[a-z][a-z0-9]*|#[0-9]+|#x[0-9a-f]+);)/gi, "&amp;");
    out.push(chunk.replace(/</g, "&lt;").replace(/>/g, "&gt;"));
  }
  function closeTo(name) {
    while (stack.length) {
      var top = stack.pop();
      out.push("</" + top + ">");
      if (top === name) return;
    }
  }

  while ((m = re.exec(s)) !== null) {
    if (m.index > last) plainText(s.slice(last, m.index));
    last = re.lastIndex;
    if (m[4]) { out.push(m[4]); continue; }
    var tag = known[String(m[2] || "").toLowerCase()];
    if (!tag) continue;
    if (m[1] === "/") {
      if (tag === "br" || tag === "hr" || tag === "img") continue;
      closeTo(tag);
      continue;
    }
    var attrs = m[3] || "";
    if (tag === "br" || tag === "hr") {
      out.push("<" + tag + " />");
    } else if (tag === "img") {
      var srcMatch = attrs.match(/\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)')/i);
      var rawSrc = srcMatch ? String(srcMatch[1] !== undefined ? srcMatch[1] : srcMatch[2]) : "";
      var src = safeImageSrc(rawSrc, imageCacheDir);
      if (src) {
        var wMatch = attrs.match(/\bwidth\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"']+))/i);
        var hMatch = attrs.match(/\bheight\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"']+))/i);
        var w = safeImageDimension(wMatch ? (wMatch[1] !== undefined ? wMatch[1] : (wMatch[2] !== undefined ? wMatch[2] : wMatch[3])) : "");
        var h = safeImageDimension(hMatch ? (hMatch[1] !== undefined ? hMatch[1] : (hMatch[2] !== undefined ? hMatch[2] : hMatch[3])) : "");
        var imgTag = '<img src="' + src + '"';
        if (w) imgTag += ' width="' + w + '"';
        if (h) imgTag += ' height="' + h + '"';
        out.push(imgTag + " />");
      }
    } else if (tag === "span") {
      var sizeMatch = attrs.match(/font-size\s*:\s*(\d+(?:\.\d+)?)px/i);
      var style = "";
      if (sizeMatch) {
        var px = Math.max(10, Math.min(cap, Math.round(Number(sizeMatch[1]))));
        style = "font-size:" + px + "px;";
      } else if (/font-family\s*:\s*monospace/i.test(attrs)) {
        style = "font-family:monospace;";
      }
      out.push(style ? ('<span style="' + style + '">') : "<span>");
      stack.push("span");
    } else if (tag === "a") {
      var hrefMatch = attrs.match(/\bhref\s*=\s*(?:"([^"]*)"|'([^']*)')/i);
      var href = hrefMatch ? String(hrefMatch[1] !== undefined ? hrefMatch[1] : hrefMatch[2])
        .replace(/&amp;/g, "&").replace(/&quot;/g, '"').replace(/&#39;/g, "'").trim() : "";
      if (/^https?:\/\//i.test(href)) {
        out.push('<a href="' + href.replace(/&/g, "&amp;").replace(/"/g, "&quot;") + '">');
        stack.push("a");
      } else {
        out.push("<span>");
        stack.push("span");
      }
    } else {
      out.push("<" + tag + ">");
      stack.push(tag);
    }
  }
  if (last < s.length) plainText(s.slice(last));
  while (stack.length) out.push("</" + stack.pop() + ">");
  return out.join("")
    .replace(/(?:<br \/>\s*){4,}/g, "<br /><br /><br />")
    .replace(/^(?:<br \/>\s*)+/, "")
    .replace(/(?:\s*<br \/>)+$/, "");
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
  var d = v ? new Date(v) : null;
  if (!d || isNaN(d.getTime())) {
    if (internalDate) {
      var n = Number(internalDate);
      if (!isNaN(n) && n > 0) d = new Date(n);
    }
  }
  if (d && !isNaN(d.getTime())) {
    // Local 12-hour time with AM/PM (e.g. "Sun, 27 Dec 4:31 PM").
    return Qt.formatDateTime(d, "ddd MMM d h:mm AP");
  }
  return v;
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
