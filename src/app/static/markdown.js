/*
 * tao 的最小 markdown 渲染器. 无依赖, 浏览器与 node 都能加载.
 *
 * 只做对话里真实用到的子集: 标题, 段落, 软换行, 硬换行, 有序/无序列表,
 * 引用, 代码围栏, 表格, 分隔线, 粗体/斜体/删除线/行内代码/链接.
 * 换行按 CommonMark 口径: 段内单个换行并成空格, 空行起新段,
 * 行尾两个空格或反斜杠才是硬换行.
 */
(function (root) {
  "use strict";

  const HTML_ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" };
  const MARK_A = "\uE000";
  const MARK_B = "\uE001";
  const SAFE_URL = /^(?:https?:|mailto:|\/(?!\/)|#)/i;
  const TABLE_SEPARATOR = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/;
  // 围栏行: 切块用 (开了还是合上只看这一行), info 用于 <code class="language-...">.
  const FENCE_LINE = /^```(\S*)\s*$/;

  function escapeHtml(text) {
    return String(text).replace(/[&<>"]/g, (ch) => HTML_ESCAPES[ch]);
  }

  function safeHref(raw) {
    const href = String(raw).trim();
    // 含占位符的 href 一律不当链接: 代码跨度或转义内容不该混进 URL.
    if (!href || /[\s<>"]/.test(href) || /[\uE000\uE001]/.test(href)) return null;
    return SAFE_URL.test(href) ? href : null;
  }

  // 行内: 行内代码与链接先占位, 再转义, 再套强调, 最后还原占位.
  // 代码跨度先取, 所以 **`read`** 会把 <code> 包进 <strong>,
  // 代码里的反斜杠按 CommonMark 原样保留.
  function inline(source) {
    const text = String(source);
    if (!/[\\`*_~\[\n\uE000\uE001]/.test(text)) return escapeHtml(text);
    return inlineInto(text, { stash: [] }, true);
  }

  function stripMarkers(text) {
    return text.replace(/\uE000\d+\uE001/g, "").replace(/[\uE000\uE001]/g, "");
  }

  function inlineInto(text, context, strip) {
    const stash = context.stash;
    const token = (html) => {
      stash.push(html);
      return "\uE000" + (stash.length - 1) + "\uE001";
    };
    let body = strip ? stripMarkers(text) : text;

    // 反斜杠转义的反引号要在取代码跨度之前变成占位符, 否则会被当成定界符.
    // 简化: 这一步也作用于代码跨度内, 所以 `a\`b` 会收成一个跨度.
    body = body.replace(/\\`/g, () => token(escapeHtml("`")));

    body = body.replace(/(`+)([^`]*?)\1/g, (match, ticks, code) => {
      const trimmed =
        code.length > 2 && code.startsWith(" ") && code.endsWith(" ") ? code.slice(1, -1) : code;
      return token("<code>" + escapeHtml(trimmed) + "</code>");
    });

    body = body.replace(/\\([\\`*_[\]()~>#+.!|-])/g, (match, ch) => token(escapeHtml(ch)));

    // 链接文字可能含外层占位符, 递归共用 stash 但不剥标记.
    if (body.includes("](")) {
      body = body.replace(/\[([^\]\n]+)\]\(([^()\s]+)\)/g, (match, label, href) => {
        const safe = safeHref(href);
        if (!safe) return match;
        return token(
          '<a href="' +
            escapeHtml(safe) +
            '" target="_blank" rel="noopener noreferrer">' +
            inlineInto(label, context, false) +
            "</a>",
        );
      });
    }

    body = escapeHtml(body);
    body = body.replace(/\*\*\*(?=\S)([^*\n]+?)\*\*\*/g, "<strong><em>$1</em></strong>");
    body = body.replace(/\*\*(?=\S)([^*\n]+?)\*\*/g, "<strong>$1</strong>");
    body = body.replace(/~~(?=\S)([^~\n]+?)~~/g, "<del>$1</del>");
    body = body.replace(/(^|[^*])\*(?=\S)([^*\n]*?\S)\*(?!\*)/g, "$1<em>$2</em>");
    body = body.replace(/(^|[^\w])_(?=\S)([^_\n]*?\S)_(?!\w)/g, "$1<em>$2</em>");
    body = body.replace(/\n/g, " ");

    // 链接文字会把更早的 token 带进 stash, 多扫两遍直到没有占位符.
    for (let pass = 0; pass < 3 && /\uE000\d+\uE001/.test(body); pass += 1) {
      body = body.replace(/\uE000(\d+)\uE001/g, (match, index) => {
        const html = stash[Number(index)];
        return typeof html === "string" ? html : "";
      });
    }
    return body;
  }

  function paragraphHtml(lines) {
    let html = "";
    lines.forEach((raw, index) => {
      if (index > 0) {
        const previous = lines[index - 1];
        html += / {2,}$/.test(previous) || /\\$/.test(previous) ? "<br>" : " ";
      }
      html += inline(raw.replace(/ {2,}$/, "").replace(/\\$/, ""));
    });
    return html;
  }

  function splitRow(line) {
    const trimmed = line.trim();
    const cells = [];
    let cell = "";
    let escaped = false;
    for (const char of trimmed) {
      if (escaped) {
        cell += char;
        escaped = false;
      } else if (char === "\\") {
        cell += char;
        escaped = true;
      } else if (char === "|") {
        cells.push(cell.trim());
        cell = "";
      } else {
        cell += char;
      }
    }
    cells.push(cell.trim());
    if (trimmed.startsWith("|")) cells.shift();
    if (trimmed.endsWith("|") && cells.length && cells.at(-1) === "") cells.pop();
    return cells;
  }

  function alignments(separator) {
    return splitRow(separator).map((cell) => {
      const left = cell.startsWith(":");
      const right = cell.endsWith(":");
      if (left && right) return "center";
      if (right) return "right";
      return left ? "left" : "";
    });
  }

  function renderTable(header, separator, rows) {
    const alignment = alignments(separator);
    const cell = (tag, text, index) => {
      const align = alignment[index];
      const cls = align ? ' class="md-' + align + '"' : "";
      return "<" + tag + cls + ">" + inline(text) + "</" + tag + ">";
    };
    const head =
      "<tr>" + splitRow(header).map((text, index) => cell("th", text, index)).join("") + "</tr>";
    const body = rows
      .map(
        (row) =>
          "<tr>" + splitRow(row).map((text, index) => cell("td", text, index)).join("") + "</tr>",
      )
      .join("");
    return (
      '<table class="md-table"><thead>' + head + "</thead><tbody>" + body + "</tbody></table>"
    );
  }

  function itemOf(line) {
    const match = /^(\s{0,6})([-+*]|\d+[.)])\s+(.*)$/.exec(line);
    if (!match) return null;
    return {
      indent: match[1].length,
      kind: match[2].length === 1 ? "ul" : "ol",
      text: match[3],
    };
  }

  function render(source) {
    const lines = String(source).replace(/\r\n?/g, "\n").split("\n");
    const out = [];
    const lists = [];
    let paragraph = [];
    let quote = [];
    let fence = null;
    let fenceInfo = "";

    const flushParagraph = () => {
      if (paragraph.length === 0) return;
      out.push("<p>" + paragraphHtml(paragraph) + "</p>");
      paragraph = [];
    };
    const flushQuote = () => {
      if (quote.length === 0) return;
      out.push("<blockquote>" + paragraphHtml(quote) + "</blockquote>");
      quote = [];
    };
    const flushLi = (level) => {
      if (!level.buf) return;
      out.push(paragraphHtml(level.buf));
      level.buf = null;
    };
    const closeLi = (level) => {
      if (!level.liOpen) return;
      flushLi(level);
      out.push("</li>");
      level.liOpen = false;
    };
    const closeListLevel = (level) => {
      closeLi(level);
      out.push("</" + level.kind + ">");
    };
    const closeLists = () => {
      while (lists.length > 0) closeListLevel(lists.pop());
    };
    const flushAll = () => {
      flushParagraph();
      flushQuote();
      closeLists();
    };

    let index = 0;
    while (index < lines.length) {
      const line = lines[index];

      if (fence !== null) {
        if (/^```\s*$/.test(line)) {
          const language = fenceInfo ? ' class="language-' + escapeHtml(fenceInfo) + '"' : "";
          out.push(
            "<pre><code" + language + ">" + escapeHtml(fence.join("\n")) + "</code></pre>",
          );
          fence = null;
          fenceInfo = "";
        } else {
          fence.push(line);
        }
        index += 1;
        continue;
      }
      const opening = /^```(\S*)\s*$/.exec(line);
      if (opening) {
        flushAll();
        fence = [];
        fenceInfo = opening[1];
        index += 1;
        continue;
      }

      if (!line.trim()) {
        flushParagraph();
        flushQuote();
        index += 1;
        continue;
      }

      const heading = /^(#{1,6})\s+(.+?)\s*#*\s*$/.exec(line);
      if (heading) {
        flushAll();
        const depth = heading[1].length;
        out.push("<h" + depth + ' class="md-h">' + inline(heading[2]) + "</h" + depth + ">");
        index += 1;
        continue;
      }

      if (lists.length === 0 && /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
        flushAll();
        out.push("<hr>");
        index += 1;
        continue;
      }

      const quoted = /^\s{0,3}>\s?(.*)$/.exec(line);
      if (quoted) {
        flushParagraph();
        closeLists();
        quote.push(quoted[1]);
        index += 1;
        continue;
      }

      const item = itemOf(line);
      if (item) {
        flushParagraph();
        flushQuote();
        while (lists.length > 0 && item.indent < lists[lists.length - 1].indent) {
          closeListLevel(lists.pop());
        }
        let level = lists[lists.length - 1];
        if (!level || item.indent > level.indent) {
          if (level) flushLi(level);
          level = { indent: item.indent, kind: item.kind, liOpen: false, buf: null };
          lists.push(level);
          out.push("<" + level.kind + ">");
        } else if (level.kind !== item.kind) {
          closeListLevel(lists.pop());
          level = { indent: item.indent, kind: item.kind, liOpen: false, buf: null };
          lists.push(level);
          out.push("<" + level.kind + ">");
        } else {
          closeLi(level);
        }
        out.push("<li>");
        level.liOpen = true;
        level.buf = [item.text];
        index += 1;
        continue;
      }

      if (lists.length > 0 && /^\s{2,}\S/.test(line)) {
        const level = lists[lists.length - 1];
        if (level.liOpen) {
          if (!level.buf) level.buf = [];
          level.buf.push(line.trim());
          index += 1;
          continue;
        }
      }

      if (line.includes("|") && index + 1 < lines.length && TABLE_SEPARATOR.test(lines[index + 1])) {
        flushAll();
        const separator = lines[index + 1];
        const rows = [];
        index += 2;
        while (index < lines.length && lines[index].trim() && lines[index].includes("|")) {
          rows.push(lines[index]);
          index += 1;
        }
        out.push(renderTable(line, separator, rows));
        continue;
      }

      closeLists();
      paragraph.push(line);
      index += 1;
    }

    if (fence !== null) {
      const language = fenceInfo ? ' class="language-' + escapeHtml(fenceInfo) + '"' : "";
      out.push("<pre><code" + language + ">" + escapeHtml(fence.join("\n")) + "</code></pre>");
    }
    flushAll();
    return out.join("");
  }

  // 流式用: 按空行把已完成的块切出来, 最后一段留给调用方重复渲染.
  // 代码围栏内的空行不切, 未闭合的围栏整段都算尾巴.
  function splitBlocks(source) {
    const splitter = createBlockSplitter();
    const first = splitter.push(source);
    const end = splitter.finish();
    return { blocks: first.blocks.concat(end.blocks), tail: end.tail };
  }

  // 增量切块: 游标只扫本帧新到的字符, 每帧成本与增量成正比, 与已输出总长无关.
  //
  // 分块口径与 splitBlocks 完全一致 (空行切, 围栏内不切). 只有一处有意推迟:
  // 末行是还没换行的空白行时先不切, 因为这行还可能长出正文 (如 "一  \n" 的
  // 硬换行), 而已经交出去的块收不回来. 这行一换行就切, finish() 也会补切,
  // 所以 finish 的结果与整段切块逐字一致.
  //
  // 一帧的返回:
  //   blocks       本帧新完成的块源码, 按顺序
  //   tail         当前尾巴源码 (惰性求值, 围栏增量路径不必读它)
  //   tailChanged  尾巴是否变了 (O(1), 不比较字符串)
  //   tailIsFence  尾巴里有未闭合围栏, 可以只追加增量
  //   fence        tailIsFence 时的增量信息, 否则 null
  //     info       围栏语言 (opener 里 ``` 后那串, 未转义)
  //     offset     opener 行在 tail 内的字符偏移, 0 表示整条尾巴就是围栏
  //     appended   可直接追加到 <code> 的已转义 HTML; reset 时是整段内容
  //     reset      需要重建 <pre><code> (内容起点或语言变了)
  //
  // push 只收本帧新到的字符, 自己持有归一化后的全文. text() 拿全文,
  // finish() 提交末行并给出一整段口径的 html, 调用方用它替换整块正文.
  function createBlockSplitter() {
    const chunks = []; // 归一化文本的分片, 只追加, 这样切一段不会压平全文
    const starts = []; // 每片在全文里的起点
    let total = 0;
    let pendingCR = false; // 上一帧末尾悬着的 \r, 等本帧首字符定是 \r\n 还是 \r

    let pos = 0; // 当前行行首, 也是已提交的扫描点
    let fence = false; // 已提交的围栏状态
    let openAt = -1; // 已提交围栏 opener 的行首
    let openInfo = ""; // 已提交围栏的语言
    let openContentFrom = -1; // 已提交围栏内容起点
    let tailFrom = -1; // 已提交尾巴首行行首, -1 表示尾巴为空
    let tailEnd = 0; // 已提交尾巴末行行尾 (不含换行)
    let line = freshLine(); // 末尾那行 (还没换行) 的增量判据

    let prevFence = false; // 上一帧是否在围栏里
    let prevContentFrom = -1; // 上一帧围栏内容起点
    let prevTotal = 0; // 上一帧的全文长度
    let prevFrom = -1; // 上一帧尾巴起点, 和 prevEnd 一起判 tailChanged
    let prevEnd = 0; // 上一帧尾巴终点
    // 尾巴文本缓存: 同一条尾巴只会往后长, 所以只拼新增的那段, 不重复走全文.
    let cachedFrom = -1;
    let cachedEnd = 0;
    let cachedText = "";

    function tailText(from, end) {
      if (from === -1) {
        cachedFrom = -1;
        cachedEnd = end;
        cachedText = "";
        return "";
      }
      if (from === cachedFrom && end >= cachedEnd) {
        if (end > cachedEnd) cachedText += sliceRange(cachedEnd, end);
        cachedEnd = end;
        return cachedText;
      }
      cachedFrom = from;
      cachedEnd = end;
      cachedText = sliceRange(from, end);
      return cachedText;
    }

    // 一行的两个判据都能在线推进, 不必回头切整行: 空白行 (trim 为空) 与
    // 围栏行 (/^```\S*\s*$/, 顺便带出语言). 极长的单行也只按新字符走.
    function freshLine() {
      return { ticks: 0, opened: false, spaced: false, failed: false, blank: true, info: "" };
    }

    function advanceLine(piece, from, to) {
      for (let at = from; at < to; at += 1) {
        const ch = piece[at];
        const code = piece.charCodeAt(at);
        // 空白判定: 32 < code < 0xA0 的码点一定不是空白, 其余 (含全角空格,
        // 制表符之类) 才用正则, 普通 ASCII 正文字符不进正则.
        if (line.blank) {
          if (code > 32 && code < 0xa0) line.blank = false;
          else if (code !== 32 && !/\s/.test(ch)) line.blank = false;
        }
        if (line.failed) continue;
        if (!line.opened) {
          if (ch === "`") line.ticks += 1;
          else line.failed = true;
          if (line.ticks === 3) line.opened = true;
          continue;
        }
        if (/\s/.test(ch)) line.spaced = true;
        else if (line.spaced) line.failed = true;
        else line.info += ch;
      }
    }

    function isFenceLine() {
      return line.opened && !line.failed;
    }

    function chunkIndexAt(offset) {
      let low = 0;
      let high = starts.length - 1;
      while (low < high) {
        const mid = (low + high + 1) >> 1;
        if (starts[mid] <= offset) low = mid;
        else high = mid - 1;
      }
      return low;
    }

    // 取 [start, end), 只拼接涉及的分片.
    function sliceRange(start, end) {
      if (end <= start || chunks.length === 0) return "";
      let index = chunkIndexAt(start);
      let at = start;
      let out = "";
      while (index < chunks.length && at < end) {
        const chunk = chunks[index];
        const chunkStart = starts[index];
        const take = Math.min(end, chunkStart + chunk.length) - at;
        out += chunk.slice(at - chunkStart, at - chunkStart + take);
        at += take;
        index += 1;
      }
      return out;
    }

    function appendPiece(piece) {
      if (piece.length === 0) return;
      chunks.push(piece);
      starts.push(total);
      total += piece.length;
    }

    // 一行已经换行, 按 splitBlocks 的顺序提交: 先切围栏状态, 再判空行.
    function commitLine(start, end, blocks) {
      if (isFenceLine()) {
        fence = !fence;
        openAt = fence ? start : -1;
        openInfo = fence ? line.info : "";
        openContentFrom = fence ? end + 1 : -1;
      }
      if (!fence && line.blank) {
        if (tailFrom !== -1) {
          blocks.push(sliceRange(tailFrom, tailEnd));
          tailFrom = -1;
        }
      } else {
        if (tailFrom === -1) tailFrom = start;
        tailEnd = end;
      }
      line = freshLine();
    }

    function push(chunk) {
      let piece = String(chunk);
      if (pendingCR) {
        piece = "\r" + piece;
        pendingCR = false;
      }
      if (piece.length > 0 && piece.charCodeAt(piece.length - 1) === 13) {
        piece = piece.slice(0, -1);
        pendingCR = true;
      }
      if (piece.length > 0 && piece.includes("\r")) piece = piece.replace(/\r\n?/g, "\n");
      const pieceStart = total;
      appendPiece(piece);

      const blocks = [];
      let at = 0;
      while (at < piece.length) {
        const nl = piece.indexOf("\n", at);
        if (nl === -1) {
          advanceLine(piece, at, piece.length);
          break;
        }
        advanceLine(piece, at, nl);
        const lineEnd = pieceStart + nl;
        commitLine(pos, lineEnd, blocks);
        pos = lineEnd + 1;
        at = nl + 1;
      }

      const fenceLine = isFenceLine();
      const displayFence = fenceLine ? !fence : fence;
      let from;
      let end;
      let fenceInfo = null;
      if (!displayFence && line.blank) {
        // 未换行的空白末行不算数: 它下一帧就可能长出正文 (见 "一  \n二"),
        // 整段口径那时就不切了, 而交出去的块收不回来. 所以先不切, 尾巴停在
        // 上一行行尾; 这行换了行才提交, finish() 也会补切.
        from = tailFrom;
        end = tailEnd;
      } else {
        if (tailFrom === -1) tailFrom = pos; // 非空行不会退回空行, 归属可以提交
        from = tailFrom;
        end = total;
        if (displayFence) {
          const openerAt = fenceLine ? pos : openAt;
          const contentFrom = fenceLine ? total : openContentFrom;
          const reset = !prevFence || contentFrom !== prevContentFrom;
          const appendedFrom = reset ? contentFrom : prevTotal;
          fenceInfo = {
            info: fenceLine ? line.info : openInfo,
            offset: openerAt - from,
            appended: escapeHtml(sliceRange(appendedFrom, total)),
            reset,
          };
          prevContentFrom = contentFrom;
        }
      }
      prevFence = fenceInfo !== null;

      const tailChanged = from !== prevFrom || (from !== -1 && end !== prevEnd);
      prevFrom = from;
      prevEnd = end;
      prevTotal = total;

      let tailValue;
      const frame = { blocks, tailChanged, tailIsFence: fenceInfo !== null, fence: fenceInfo };
      Object.defineProperty(frame, "tail", {
        enumerable: true,
        get() {
          if (tailValue === undefined) tailValue = tailText(from, end);
          return tailValue;
        },
      });
      return frame;
    }

    function finish() {
      const blocks = [];
      if (pendingCR) {
        // 流到头了, 悬着的 \r 落成换行, 它前面那行现在算数.
        pendingCR = false;
        appendPiece("\n");
        commitLine(pos, total - 1, blocks);
        pos = total;
      }
      const finishFence = isFenceLine() ? !fence : fence;
      if (!finishFence && line.blank) {
        // 末尾的空白行就是切点: 前面攒的尾巴成块, 这行本身不进尾巴.
        if (tailFrom !== -1) {
          blocks.push(sliceRange(tailFrom, tailEnd));
          tailFrom = -1;
        }
      } else if (tailFrom === -1) {
        tailFrom = pos;
        tailEnd = total;
      } else {
        tailEnd = total;
      }
      const text = chunks.join("");
      const tail = tailFrom === -1 ? "" : tailText(tailFrom, tailEnd);
      // html 也惰性求值: 只取 blocks/tail 的调用方 (老 splitBlocks) 不该为它付一次渲染.
      let htmlValue;
      const result = { blocks, tail, text };
      Object.defineProperty(result, "html", {
        enumerable: true,
        get() {
          if (htmlValue === undefined) htmlValue = render(text);
          return htmlValue;
        },
      });
      return result;
    }

    return { push, finish, text() { return chunks.join(""); } };
  }

  // 尾巴整段重渲染的时间预算. 上一次整段渲染花了 cost, 就至少等 cost 的
  // costFactor 倍再渲染下一次, 但不小于 minGap (约一帧), 于是尾巴渲染最多
  // 占掉 1 / costFactor 的帧时间. 便宜的尾巴每帧照常渲染, 只有贵尾巴才降频.
  // 最后一段必须无条件整段渲染一次 (调用方在 finish 时做).
  function createTailThrottle(minGapMs, costFactor) {
    const floor = typeof minGapMs === "number" && minGapMs > 0 ? minGapMs : 16;
    const factor = typeof costFactor === "number" && costFactor >= 1 ? costFactor : 4;
    let nextAt = 0;
    return {
      due(now) {
        return now >= nextAt;
      },
      record(now, costMs) {
        const cost = typeof costMs === "number" && costMs > 0 ? costMs : 0;
        nextAt = now + Math.max(floor, cost * factor);
      },
    };
  }

  const api = { escapeHtml, inline, render, splitBlocks, createBlockSplitter, createTailThrottle };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.LearnMarkdown = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
