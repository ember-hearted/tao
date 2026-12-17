"use strict";
/*
 * 聊天区宽度: 对话列两侧各一条 10px 透明拖拽条, 拖任意一侧都对称改宽.
 * 参照 DSH: 默认 760, 最窄 640, 最宽为可用宽度减 176 (两侧各留 88px 放拖拽条),
 * 宽度写 localStorage; 键盘左右键可调, Home / End 到两端.
 * 只接管宽度, 不碰消息渲染; app.js 留在原处, 这里只读 DOM.
 */
(() => {
  const stage = document.querySelector(".stage");
  const scroll = document.querySelector(".stage__body");
  const thread = document.getElementById("chat");
  if (!stage || !scroll || !thread) return;

  const KEY = "learn.chat.width";
  const MIN = 640;
  const DEFAULT = 760;
  const EDGE = 176;
  const STEP = 16;
  const DESKTOP = "(min-width: 901px)";

  const desktop = () => window.matchMedia(DESKTOP).matches;
  const clamp = (value, lo, hi) => Math.min(hi, Math.max(lo, value));
  const threadWidth = () => thread.getBoundingClientRect().width;

  function readPref() {
    try {
      const value = Number(localStorage.getItem(KEY));
      return Number.isFinite(value) && value > 0 ? value : DEFAULT;
    } catch {
      return DEFAULT;
    }
  }

  function save(width) {
    try {
      localStorage.setItem(KEY, String(Math.round(width)));
    } catch {
      /* 隐私模式没有 localStorage; 只影响下次打开. */
    }
  }

  let pref = readPref();
  let drag = null;

  function makeHandle(side) {
    const handle = document.createElement("div");
    handle.className = "width-handle";
    handle.dataset.side = side;
    handle.dataset.dragging = "false";
    handle.hidden = true;
    handle.tabIndex = 0;
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "vertical");
    handle.setAttribute("aria-controls", "chat");
    handle.setAttribute("aria-label", "调整聊天区宽度（" + (side === "left" ? "左" : "右") + "侧）");
    return handle;
  }

  const left = makeHandle("left");
  const right = makeHandle("right");

  function bounds() {
    const available = Math.max(0, scroll.clientWidth - 48);
    const min = Math.min(MIN, available);
    const max = Math.max(min, available - EDGE);
    return { min: Math.round(min), max: Math.round(max) };
  }

  function apply(width) {
    const b = bounds();
    const next = desktop() ? clamp(Math.round(width), b.min, b.max) : Math.round(width);
    stage.style.setProperty("--chat-w", next + "px");
    sync();
    return next;
  }

  function sync() {
    const stageRect = stage.getBoundingClientRect();
    const bodyRect = scroll.getBoundingClientRect();
    const threadRect = thread.getBoundingClientRect();
    const b = bounds();
    const width = Math.round(threadRect.width);
    const wide = desktop() && width > 0 && b.max - b.min >= STEP;
    const leftStrip = wide ? clamp(threadRect.left - bodyRect.left - 48, 0, 10) : 0;
    const rightStrip = wide ? clamp(bodyRect.right - threadRect.right - 48, 0, 10) : 0;
    const show = leftStrip >= 1 && rightStrip >= 1;

    for (const [handle, strip] of [
      [left, leftStrip],
      [right, rightStrip],
    ]) {
      const side = handle.dataset.side;

      if (show) {
        handle.hidden = false;
        handle.style.width = strip + "px";
        handle.style.left =
          (side === "left"
            ? threadRect.left - stageRect.left - 24 - strip
            : threadRect.right - stageRect.left + 24) + "px";
      } else {
        handle.hidden = true;
      }

      handle.setAttribute("aria-valuemin", String(b.min));
      handle.setAttribute("aria-valuemax", String(b.max));
      handle.setAttribute("aria-valuenow", String(width));
      handle.setAttribute("aria-valuetext", "聊天区宽度 " + width + " 像素");
      handle.title = "拖动调整聊天区宽度（" + width + "px，" + b.min + "–" + b.max + "）";
    }
  }

  function refresh() {
    const b = bounds();
    const next = desktop() ? clamp(pref, b.min, b.max) : pref;
    const current = Number.parseFloat(stage.style.getPropertyValue("--chat-w"));
    if (!Number.isFinite(current) || Math.abs(current - next) > 0.5) {
      stage.style.setProperty("--chat-w", Math.round(next) + "px");
    }
    sync();
  }

  function glow(handle, event) {
    const rect = handle.getBoundingClientRect();
    handle.style.setProperty("--handle-y", clamp(event.clientY - rect.top, 0, rect.height) + "px");
  }

  function finishDrag(handle) {
    if (!drag) return;
    const pointerId = drag.pointerId;
    drag = null;
    handle.dataset.dragging = "false";
    document.body.classList.remove("is-resizing");
    if (handle.hasPointerCapture(pointerId)) {
      try {
        handle.releasePointerCapture(pointerId);
      } catch {
        /* 指针已经结束, 没有可释放的捕获. */
      }
    }
  }

  function moveDrag(event) {
    if (!drag) return;
    const dx = event.clientX - drag.x;
    if (Math.abs(dx) >= 1) drag.moved = true;
    const outward = drag.side === "left" ? -dx : dx;
    const b = bounds();
    apply(clamp(drag.width + outward * 2, b.min, b.max));
  }

  function pointerDown(event, handle) {
    if (event.button !== 0) return;
    const width = threadWidth();
    if (!(width > 0)) return;
    drag = {
      handle,
      pointerId: event.pointerId,
      side: handle.dataset.side,
      x: event.clientX,
      width,
      moved: false,
    };
    glow(handle, event);
    try {
      handle.setPointerCapture(event.pointerId);
    } catch {
      /* 捕获失败时仍可拖, 只是指针移出后可能断. */
    }
    handle.dataset.dragging = "true";
    document.body.classList.add("is-resizing");
    event.preventDefault();
  }

  function pointerMove(event, handle) {
    glow(handle, event);
    if (!drag || drag.handle !== handle || drag.pointerId !== event.pointerId) return;
    moveDrag(event);
  }

  function pointerUp(event, handle) {
    if (!drag || drag.handle !== handle || drag.pointerId !== event.pointerId) return;
    glow(handle, event);
    moveDrag(event);
    const moved = drag.moved;
    const width = threadWidth();
    finishDrag(handle);
    if (moved) {
      pref = Math.round(width);
      save(pref);
    }
    sync();
  }

  function pointerCancel(handle) {
    if (!drag || drag.handle !== handle) return;
    const width = drag.width;
    finishDrag(handle);
    apply(width);
  }

  function keyDrag(event, handle) {
    if (!desktop()) return;
    const b = bounds();
    const width = threadWidth();
    let next;
    if (event.key === "Home") next = b.min;
    else if (event.key === "End") next = b.max;
    else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      const grow =
        (handle.dataset.side === "left" && event.key === "ArrowLeft") ||
        (handle.dataset.side === "right" && event.key === "ArrowRight");
      next = width + (grow ? STEP : -STEP);
    } else {
      return;
    }
    event.preventDefault();
    apply(next);
    pref = Math.round(threadWidth());
    save(pref);
    sync();
  }

  function wheel(event) {
    if (event.ctrlKey || event.deltaY === 0) return;
    const line = Number.parseFloat(getComputedStyle(scroll).lineHeight) || 16;
    const delta =
      event.deltaMode === 1 ? event.deltaY * line : event.deltaMode === 2 ? event.deltaY * scroll.clientHeight : event.deltaY;
    scroll.scrollBy({ top: delta });
    event.preventDefault();
  }

  for (const handle of [left, right]) {
    handle.addEventListener("pointerdown", (event) => pointerDown(event, handle));
    handle.addEventListener("pointermove", (event) => pointerMove(event, handle));
    handle.addEventListener("pointerup", (event) => pointerUp(event, handle));
    handle.addEventListener("pointercancel", () => pointerCancel(handle));
    handle.addEventListener("lostpointercapture", () => pointerCancel(handle));
    handle.addEventListener("keydown", (event) => keyDrag(event, handle));
    handle.addEventListener("wheel", wheel, { passive: false });
  }

  stage.append(left, right);

  let frame = 0;
  function schedule() {
    if (frame) return;
    frame = window.requestAnimationFrame(() => {
      frame = 0;
      if (drag) sync();
      else refresh();
    });
  }

  const observer = new ResizeObserver(schedule);
  observer.observe(scroll);
  observer.observe(thread);
  window.addEventListener("resize", schedule, { passive: true });

  refresh();
})();
