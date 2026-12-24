"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

const ROOT = path.join(__dirname, "..", "..", "src", "app", "static");
const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
};

function startServer() {
  const server = http.createServer((req, res) => {
    const url = new URL(req.url || "/", "http://127.0.0.1");
    if (url.pathname.startsWith("/api/")) {
      res.writeHead(404, { "content-type": "application/json" });
      res.end("{}");
      return;
    }
    const relative = decodeURIComponent(url.pathname === "/" ? "/index.html" : url.pathname);
    const file = path.normalize(path.join(ROOT, relative));
    if (!file.startsWith(ROOT)) {
      res.writeHead(403);
      res.end();
      return;
    }
    fs.readFile(file, (error, data) => {
      if (error) {
        res.writeHead(404);
        res.end();
        return;
      }
      res.writeHead(200, { "content-type": TYPES[path.extname(file)] || "application/octet-stream" });
      res.end(data);
    });
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

function listen(server) {
  const address = server.address();
  return `http://127.0.0.1:${address.port}/`;
}

function block(css, pattern) {
  return pattern.exec(css)?.[1] || "";
}

function hex(value) {
  const raw = value.replace("#", "");
  return [0, 2, 4].map((index) => parseInt(raw.slice(index, index + 2), 16));
}

function luminance(color) {
  const parts = color.map((value) => {
    const unit = value / 255;
    return unit <= 0.03928 ? unit / 12.92 : ((unit + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * parts[0] + 0.7152 * parts[1] + 0.0722 * parts[2];
}

function contrast(first, second) {
  const a = luminance(first);
  const b = luminance(second);
  return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
}

function token(theme, name) {
  const match = new RegExp(`${name}:\\s*(#[0-9a-f]{6})`, "i").exec(theme);
  assert.ok(match, `${name} is defined as a hex color`);
  return hex(match[1]);
}

test("text selection palette uses a solid background without forcing ink color", () => {
  const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");
  const dark = block(css, /:root\s*\{([\s\S]*?)\n\}/);
  const light = block(css, /:root\[data-theme="light"\]\s*\{([\s\S]*?)\n\}/);
  assert.ok(dark.includes("--selection-bg:"));
  assert.ok(light.includes("--selection-bg:"));
  assert.doesNotMatch(css, /--selection-ink/);
  const selection = block(css, /::selection\s*\{([\s\S]*?)\}/);
  assert.match(selection, /background:\s*var\(--selection-bg\)/);
  assert.doesNotMatch(selection, /\bcolor\s*:/);
  const moz = block(css, /::-moz-selection\s*\{([\s\S]*?)\}/);
  assert.match(moz, /background:\s*var\(--selection-bg\)/);
  assert.doesNotMatch(moz, /\bcolor\s*:/);
  assert.doesNotMatch(css, /::selection\s*\{[^}]*background:\s*var\(--accent\)/s);
  assert.match(dark, /--selection-bg:\s*#4a332b/);
  assert.match(light, /--selection-bg:\s*#f4e2d9/);
  for (const foreground of ["--text", "--muted", "--ink", "--accent-text"]) {
    assert.ok(
      contrast(token(dark, "--selection-bg"), token(dark, foreground)) >= 4.5,
      `dark ${foreground} on selection`,
    );
    assert.ok(
      contrast(token(light, "--selection-bg"), token(light, foreground)) >= 4.5,
      `light ${foreground} on selection`,
    );
  }
});

test("input, message and file link selection use the theme token", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(() => {
      resetChat();
      fileSession = "local";
      renderHistory([
        { role: "user", text: "用户消息可选择", files: [{ name: "sample.txt", id: "ref" }] },
        { role: "assistant", text: "看 \`alpha\` 与 \`tests/test_web.py\` 这里" },
      ]);
      const input = document.getElementById("input");
      const userText = document.querySelector(".msg--user .msg__body");
      const assistantText = document.querySelector(".msg--agent .text");
      const fileLink = chatEl.querySelector("button.file-link");
      const inlineCode = assistantText.querySelector("code");
      const codeLink = assistantText.querySelector("code button.file-link");
      const codeStyle = getComputedStyle(inlineCode);
      const textStyle = getComputedStyle(assistantText);
      const code = {
        paddingLeft: codeStyle.paddingLeft,
        paddingRight: codeStyle.paddingRight,
        borderLeftWidth: codeStyle.borderLeftWidth,
        borderRightWidth: codeStyle.borderRightWidth,
        lineHeight: codeStyle.lineHeight,
        textLineHeight: textStyle.lineHeight,
        codeLinkLineHeight: getComputedStyle(codeLink).lineHeight,
      };
      const probe = document.createElement("div");
      probe.style.backgroundColor = "var(--selection-bg)";
      document.body.append(probe);
      const sample = () => {
        const expected = getComputedStyle(probe).backgroundColor;
        const pick = (element) => getComputedStyle(element, "::selection").backgroundColor;
        return {
          expected,
          input: pick(input),
          user: pick(userText),
          assistant: pick(assistantText),
          link: pick(fileLink),
          inputUserSelect: getComputedStyle(input).userSelect,
          messageUserSelect: getComputedStyle(assistantText).userSelect,
          linkUserSelect: getComputedStyle(fileLink).userSelect,
        };
      };
      applyTheme("dark", false);
      const dark = sample();
      applyTheme("light", false);
      const light = sample();
      probe.remove();
      return { dark, light, code };
    })()`);
    assert.deepEqual(result.code, {
      paddingLeft: "0px",
      paddingRight: "0px",
      borderLeftWidth: "0px",
      borderRightWidth: "0px",
      lineHeight: "26.25px",
      textLineHeight: "26.25px",
      codeLinkLineHeight: "26.25px",
    });
    for (const [name, theme] of Object.entries({ dark: result.dark, light: result.light })) {
      for (const key of ["input", "user", "assistant", "link"]) {
        assert.equal(theme[key], theme.expected, `${name} ${key} selection`);
      }
      assert.equal(theme.inputUserSelect, "auto");
      assert.equal(theme.messageUserSelect, "auto");
      assert.equal(theme.linkUserSelect, "text");
    }
    assert.equal(result.dark.expected, "rgb(74, 51, 43)");
    assert.equal(result.light.expected, "rgb(244, 226, 217)");
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
