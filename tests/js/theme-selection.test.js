"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const ROOT = path.join(__dirname, "..", "..", "src", "app", "static");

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

function selectionContrast(theme) {
  const background = hex(/--stage-bg:\s*(#[0-9a-f]{6})/i.exec(theme)[1]);
  const ink = hex(/--selection-ink:\s*(#[0-9a-f]{6})/i.exec(theme)[1]);
  const match = /--selection-bg:\s*rgb\(([\d.]+)\s+([\d.]+)\s+([\d.]+)\s*\/\s*([\d.]+)%\)/.exec(theme);
  assert.ok(match, "selection background uses rgb with an alpha percentage");
  const alpha = Number(match[4]) / 100;
  const blended = [1, 2, 3].map((index) => {
    const foreground = Number(match[index]);
    const under = background[index - 1];
    return Math.round(foreground * alpha + under * (1 - alpha));
  });
  return contrast(blended, ink);
}

test("text selection palette works for both themes across all selectable areas", () => {
  const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");
  const dark = block(css, /:root\s*\{([\s\S]*?)\n\}/);
  const light = block(css, /:root\[data-theme="light"\]\s*\{([\s\S]*?)\n\}/);
  assert.ok(dark.includes("--selection-bg:") && dark.includes("--selection-ink:"));
  assert.ok(light.includes("--selection-bg:") && light.includes("--selection-ink:"));
  assert.match(css, /::selection\s*\{[^}]*background:\s*var\(--selection-bg\)[^}]*color:\s*var\(--selection-ink\)/s);
  assert.match(css, /::-moz-selection\s*\{[^}]*background:\s*var\(--selection-bg\)[^}]*color:\s*var\(--selection-ink\)/s);
  assert.doesNotMatch(css, /::selection\s*\{[^}]*background:\s*var\(--accent\)/s);
  assert.ok(selectionContrast(dark) >= 4.5);
  assert.ok(selectionContrast(light) >= 4.5);
});
