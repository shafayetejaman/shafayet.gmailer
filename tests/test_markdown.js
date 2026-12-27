import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const modelPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "GmailerModel.js");
const source = fs.readFileSync(modelPath, "utf8").replace(/^\.pragma library/, "");
const Model = new Function(`${source}\nreturn { markdownSafe, safeMarkdownUrl, previewRichText, sanitizePreviewHtml, safeImageSrc, safeImageDimension, shortDate };`)();

test("preserves safe Markdown formatting", () => {
  const md = [
    "# Heading",
    "",
    "Hi **bold**, *italic*, `code`, and [docs](https://example.com/guide).",
    "",
    "- item one",
    "- item two",
    "",
    "```js",
    "const x = 1;",
    "```",
    "",
    "> quoted text",
    "",
    "---",
  ].join("\n");
  assert.equal(Model.markdownSafe(md), md);
});

test("decodes entities safely in rich text", () => {
  assert.equal(Model.markdownSafe("Tom &amp; Jerry &lt;b&gt;not bold&lt;/b&gt;"), "Tom & Jerry <b>not bold</b>");
  assert.equal(Model.previewRichText("Tom &amp; Jerry &lt;b&gt;not bold&lt;/b&gt;"), "Tom &amp; Jerry &lt;b&gt;not bold&lt;/b&gt;");
});

test("strips raw HTML including remote images and scripts", () => {
  const input = '<img src="https://evil.example/t.png" onerror="alert(1)">\n\n<script>alert(1)</script>\n\n<b>raw</b> text';
  const out = Model.markdownSafe(input);
  assert.equal(out.includes("evil.example"), false);
  assert.equal(out.includes("alert"), false);
  assert.equal(out.includes("<"), false);
  assert.equal(out.includes("raw"), true);
  // Math-like comparisons are not HTML tags.
  assert.equal(Model.markdownSafe("if (a <b && c > d) then x < y"), "if (a <b && c > d) then x < y");
});

test("strips Markdown image syntax without loading remote URLs", () => {
  const out = Model.markdownSafe('![Logo](https://evil.example/pixel.png "t") and ![](https://evil.example/x.png)');
  assert.equal(out.includes("evil.example"), false);
  assert.equal(out.trim(), "Logo and");
});

test("allows only http(s) in inline links, autolinks and reference definitions", () => {
  assert.equal(
    Model.markdownSafe("[bad](javascript:alert(1)) [ok](https://example.com \"title\") [ftp](ftp://files.example.com)"),
    "bad [ok](https://example.com) ftp",
  );
  assert.equal(
    Model.markdownSafe("<https://example.org> <javascript:alert(1)>"),
    "https://example.org javascript:alert(1)",
  );
  const ref = Model.markdownSafe("[ref][r] [badref][b]\n\n[r]: https://example.net\n[b]: javascript:alert(1)");
  assert.equal(ref, "[ref][r] [badref][b]\n\n[r]: https://example.net\n");
});

test("handles nested parentheses in link destinations", () => {
  assert.equal(
    Model.markdownSafe("[wiki](https://en.wikipedia.org/wiki/Foo_(bar)) [bad](javascript:alert(1))"),
    "[wiki](https://en.wikipedia.org/wiki/Foo_(bar)) bad",
  );
});

test("handles null and empty input", () => {
  assert.equal(Model.markdownSafe(null), "");
  assert.equal(Model.markdownSafe(undefined), "");
  assert.equal(Model.markdownSafe(""), "");
  assert.equal(Model.previewRichText(null), "");
});

test("preserves single line breaks and caps blank lines at two empty lines", () => {
  const input = "Line one\nLine two\n\nNext paragraph\n\n\n\n\nToo many blanks";
  const html = Model.previewRichText(input);
  assert.equal(html, "Line one<br />Line two<br /><br />Next paragraph<br /><br /><br />Too many blanks");
});

test("renders Markdown inline and block formatting as safe rich text", () => {
  const html = Model.previewRichText("# Heading\n\n**bold**, *italic*, `code`, [docs](https://example.com)\n\n- one\n- two\n\n> quoted");
  assert.equal(html, "<b>Heading</b><br /><br /><b>bold</b>, <i>italic</i>, " +
    '<span style="font-family:monospace;">code</span>, <a href="https://example.com">docs</a>' +
    "<br /><br />•&nbsp;one<br />•&nbsp;two<br /><br />&nbsp;&nbsp;&nbsp;&nbsp;quoted");
});

test("rich text never emits untrusted tags or unsafe links", () => {
  const html = Model.previewRichText('<img src="https://evil.example/x.png"> <b>raw</b> [bad](javascript:alert(1)) https://evil.example/?a=1&b=2');
  assert.equal(html.includes("<img"), false);
  assert.equal(html.includes("<b>raw"), false);
  assert.equal(html.includes("javascript:"), false);
  assert.ok(html.includes('<a href="https://evil.example/?a=1&amp;b=2">'));
});

test("shortens bare URLs to their host while keeping the full clickable href", () => {
  const html = Model.previewRichText("Visit https://www.example.com/long/path?a=1&b=2, or <https://example.org/x>.");
  assert.equal(html,
    'Visit <a href="https://www.example.com/long/path?a=1&amp;b=2">example.com</a>, ' +
    'or <a href="https://example.org/x">example.org</a>.');
});

test("sanitizePreviewHtml preserves safe formatting and caps font sizes", () => {
  const html = '<b>bold</b><br /><span style="font-size:18px;"><b>Heading</b></span>' +
    '<span style="font-size:99px;">Huge</span><span style="font-family:monospace;">code</span>' +
    '<a href="https://example.com/?a=1&amp;b=2">link</a>';
  assert.equal(Model.sanitizePreviewHtml(html),
    '<b>bold</b><br /><span style="font-size:18px;"><b>Heading</b></span>' +
    '<span style="font-size:20px;">Huge</span><span style="font-family:monospace;">code</span>' +
    '<a href="https://example.com/?a=1&amp;b=2">link</a>');
  assert.equal(Model.sanitizePreviewHtml('<span style="font-size:40px;">Huge</span>', 17),
    '<span style="font-size:17px;">Huge</span>');
});

test("sanitizePreviewHtml strips unsafe tags, attributes and links", () => {
  const html = '<img src="https://evil.example/p.png" onerror="alert(1)"> ' +
    '<script>alert(1)</script><b style="color:red">ok</b> ' +
    '<a href="javascript:alert(1)">bad</a> Tom &amp; Jerry &lt;3';
  const out = Model.sanitizePreviewHtml(html);
  assert.equal(out.includes("<img"), false);
  assert.equal(out.includes("<script"), false);
  assert.equal(out.includes("evil.example"), false);
  assert.equal(out.includes("javascript:"), false);
  assert.equal(out.includes("color:red"), false);
  assert.ok(out.includes("<b>ok</b>"));
  assert.ok(out.includes("Tom &amp; Jerry &lt;3"));
});

test("sanitizePreviewHtml caps blank lines at two empty lines", () => {
  assert.equal(Model.sanitizePreviewHtml("A<br /><br /><br /><br /><br />B"), "A<br /><br /><br />B");
});

test("sanitizePreviewHtml allows only local cache images with safe width and height", () => {
  const dir = "/tmp/gmailer-test/.local/state/omarchy/gmailer/images";
  const good = `file://${dir}/deadbeef.png`;
  assert.equal(
    Model.sanitizePreviewHtml(`Hi <img src="${good}" width="400" height="300" onerror="alert(1)" />`, 15, dir),
    `Hi <img src="${good}" width="400" height="300" />`
  );
  assert.equal(
    Model.sanitizePreviewHtml(`<img src="file://${dir}/a1.webp" width="12" height="8" />`, 15, dir),
    `<img src="file://${dir}/a1.webp" width="12" height="8" />`
  );
  assert.equal(
    Model.sanitizePreviewHtml(`<img src="${good}" width="nope" height="9999" />`, 15, dir),
    `<img src="${good}" />`
  );
  // No cache dir passed -> no <img> emitted at all (blocked-by-default).
  assert.equal(Model.sanitizePreviewHtml(`<img src="${good}" width="400" />`).includes("<img"), false);
});

test("sanitizePreviewHtml rejects remote, encoded, and out-of-cache image src values", () => {
  const dir = "/tmp/gmailer-test/.local/state/omarchy/gmailer/images";
  const bad = [
    "https://evil.example/p.png",
    "http://evil.example/p.png",
    "data:image/png;base64,iVBORw0KGgo=",
    "javascript:alert(1)",
    "cid:logo@example",
    "/etc/passwd",
    "file:///etc/passwd",
    `file://${dir}/../secret.png`,
    `file://${dir}/%2e%2e/secret.png`,
    `file://${dir}/sub/pic.png`,
    `file://${dir}/pic.svg`,
    `file://${dir}/pic.exe`,
    `file://${dir}/pic.png?x=1`,
    `file://${dir}/pic.png#frag`,
    `file://evil.example${dir}/pic.png`,
    `file://${dir}/pic.png%00.txt`,
  ];
  for (const src of bad) {
    const out = Model.sanitizePreviewHtml(`<img src="${src}" alt="fallback" onerror="alert(1)" />`, 15, dir);
    assert.equal(out.includes("<img"), false, `accepted bad src: ${src}`);
    assert.equal(out.includes("alert(1)"), false);
  }
  assert.equal(Model.safeImageDimension("4000"), 4000);
  assert.equal(Model.safeImageDimension("4001"), 0);
  assert.equal(Model.safeImageDimension("-1"), 0);
});

test("shortDate uses local 12-hour AM/PM time", () => {
  const prev = globalThis.Qt;
  let usedFormat = "";
  globalThis.Qt = {
    formatDateTime: (d, fmt) => {
      usedFormat = fmt;
      const h = d.getHours();
      return `${h % 12 || 12}:${String(d.getMinutes()).padStart(2, "0")} ${h < 12 ? "AM" : "PM"}`;
    },
  };
  try {
    const out = Model.shortDate("Sun, 27 Dec 2026 10:23:45 +0000");
    assert.equal(usedFormat, "ddd MMM d h:mm AP");
    assert.match(out, /^\d{1,2}:\d{2} (AM|PM)$/);
    Model.shortDate("", "1798369111000");
    assert.equal(usedFormat, "ddd MMM d h:mm AP");
  } finally {
    globalThis.Qt = prev;
  }
});
