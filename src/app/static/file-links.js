(function () {
  "use strict";

  const common = /^(?:README|LICENSE|COPYING|CHANGELOG|Makefile|Dockerfile|Containerfile|Justfile|Gemfile|Procfile|Jenkinsfile|Rakefile|CMakeLists\.txt|\.(?:env|gitignore|gitattributes|dockerignore|editorconfig|npmrc|prettierrc|eslintrc|bashrc|zshrc))$/i;
  const extension = /\.(?:[cm]?[jt]sx?|vue|svelte|html?|css|scss|less|py[iw]?|pyx|go|rs|java|kt|swift|dart|rb|php|lua|c|cc|cpp|h|hpp|cs|sh|bash|ps1|cmd|bat|sql|mdx?|markdown|rst|txt|jsonc?|ya?ml|toml|xml|ini|cfg|conf|lock|log|csv|tsv|svg|png|jpe?g|gif|webp|pdf|ipynb|gradle|mod|sum|proto|wasm|zip)$/i;

  function parse(text) {
    if (typeof text !== "string") return null;
    const raw = text.trim();
    const loc = /(?::(\d+)(?::(\d+))?|#L(\d+)(?:C(\d+))?)$/i.exec(raw);
    const path = loc ? raw.slice(0, loc.index) : raw;
    const line = Number(loc?.[1] ?? loc?.[3] ?? 1);
    const column = Number(loc?.[2] ?? loc?.[4] ?? 1);
    if (![line, column].every(n => Number.isSafeInteger(n) && n > 0)) return null;

    const local = path.replace(/^[a-z]:(?=[\\/])/i, "");
    if (!/^[\p{L}\p{N}_./\\~-][\p{L}\p{N}_.+ /\\~-]*$/u.test(local)) return null;
    if (/^-|[/\\]{2}|^(?:www\.|[^/\\]+\.(?:com|org|net|io|dev|cn|ai)\/)/i.test(local)) return null;
    const segments = local.split(/[/\\]/);
    if (local.includes(" ")) {
      if (segments[0].includes(" ") || / (?:-|[/\\])|[/\\](?:python3?|node|bash|sh|git|cat) /i.test(local)) return null;
    }
    const name = segments.pop();
    const suffix = segments.length ? /\.[a-z]\w{0,15}$/i : extension;
    if (!common.test(name) && (!suffix.test(name) || name.lastIndexOf(".") < 1)) return null;
    return { path, line, column };
  }

  // Match whole tokens so a rejected URL cannot yield a clickable path suffix.
  const tokens = /(?:[a-zA-Z][\w+.-]*:\/\/|www\.)[^\s，。；、]+|```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)|\[([^\]\n]+)\]\(([^()\s]+)\)|[^\s\[\]()（）【】，。；：、！？,;!"'“”‘’]+/g;

  function linkText(node, inline) {
    const text = node.data;
    if (!text.includes(".") && !/readme|license|copying|changelog|file/i.test(text)) return;
    const parts = [];
    let start = 0;
    for (const match of text.matchAll(inline ? /^.+$/g : tokens)) {
      const [raw, label, target] = match;
      const visible = label ?? (inline ? raw : raw.replace(/[.:]$/, ""));
      const ref = parse(target ?? visible);
      if (!ref) continue;
      const button = node.ownerDocument.createElement("button");
      button.type = "button";
      button.className = "file-link";
      button.textContent = visible;
      button.dataset.filePath = ref.path;
      button.dataset.line = String(ref.line);
      button.dataset.column = String(ref.column);
      parts.push(text.slice(start, match.index), button);
      start = match.index + (label ? raw.length : visible.length);
    }
    if (parts.length) node.replaceWith(...parts, text.slice(start));
  }

  function decorate(container) {
    if (container.matches?.("pre,a,button,script,style,textarea")) return;
    for (const child of Array.from(container.childNodes)) {
      if (child.nodeType === 3) linkText(child, container.localName === "code");
      else if (child.nodeType === 1) decorate(child);
    }
  }

  const api = { parse, decorate };
  if (typeof window !== "undefined") window.TaoFileLinks = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
