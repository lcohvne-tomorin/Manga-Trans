"use strict";

const $ = (id) => document.getElementById(id);

const KIND_LABELS = {
  bubble: "对白气泡",
  narration: "旁白框",
  free: "画面文字",
  sfx: "拟声词",
};

const S = {
  dir: "",
  outDir: "",
  pages: [],
  cur: null,
  doc: null,
  mode: "orig",
  peeking: false,
  showOverlay: true,
  sel: null,
  // 批量选中：selSet 里是所有被选中的框 id；sel 是其中之一（主框/锚点），
  // 右栏精修面板、单框快捷键（E/T 等）仍然只看 sel。单选时集合里就一个元素。
  selSet: new Set(),
  addMode: false,
  // 老版本存过 "lasso"，统一迁移到 "pen"（套索已换成钢笔）
  addShape: (() => { try { const v = localStorage.getItem("mt.addShape"); return (v === "pen" || v === "lasso") ? "pen" : "rect"; } catch (e) { return "rect"; } })(),
  fonts: [],
  cfg: null,
  outVersion: 0,
  outExists: false,
  dirty: false,
  saveConflict: false,   // 上次保存是不是被乐观锁挡了（409）
  sizeAuto: true,
  areas: {},
  zoomMode: "fit",
  zoom: 1,
  filter: "all",
  search: "",
  browse: { path: "", parent: "", drives: [] },
  lastJob: null,
  jobRunning: false,
  // 整书术语表：{terms, based_on, extracted_at, model, current, use_glossary}
  // current.count 是当前全书实际对白条数，与 based_on.count 不一致就说明表可能缺词
  glossary: null,
};

/* ------------------------------------------------------------------ 工具 */

async function api(path, body, method) {
  const opt = { method: method || (body ? "POST" : "GET") };
  if (body) {
    opt.headers = { "Content-Type": "application/json" };
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  const txt = await r.text();
  let data = null;
  try {
    data = txt ? JSON.parse(txt) : null;
  } catch (e) {
    data = { detail: txt };
  }
  if (!r.ok) {
    const err = new Error((data && (data.detail || data.message)) || r.statusText);
    err.status = r.status;   // 调用方要区分 409（冲突 / 任务占用）和真正的失败
    throw err;
  }
  return data;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));
}

function toast(msg, kind) {
  const stack = $("toastStack");
  if (!stack || !msg) return;
  const el = document.createElement("div");
  el.className = "toast-item" + (kind ? " " + kind : "");
  el.textContent = msg;
  stack.appendChild(el);
  while (stack.children.length > 4) {
    stack.firstElementChild.remove();
  }
  const ttl = kind === "error" ? 4500 : 2600;
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity .18s";
    setTimeout(() => el.remove(), 200);
  }, ttl);
}

function setJobPill(text, kind, pct) {
  const pill = $("jobPill");
  if (!pill) return;
  pill.classList.remove("running", "done", "error");
  if (kind) pill.classList.add(kind);
  $("jobText").textContent = text || "就绪";
  const track = $("jobTrack");
  if (kind === "running") {
    track.hidden = false;
    $("jobFill").style.width = (pct != null ? pct : 10) + "%";
  } else {
    track.hidden = true;
    $("jobFill").style.width = "0%";
  }
}

const MODAL_EXIT_MS = 140;

/* 所有弹窗统一走这两个函数：进场淡入+去模糊，退场反向，靠 CSS 动画完成 */
function openModal(el) {
  if (!el) return;
  clearTimeout(el._closeTimer);
  el._closeTimer = null;
  el.classList.remove("closing");
  el.hidden = false;
}

function closeModal(el) {
  if (!el || el.hidden) return;
  clearTimeout(el._closeTimer);
  el.classList.add("closing");
  el._closeTimer = setTimeout(() => {
    el.hidden = true;
    el.classList.remove("closing");
    el._closeTimer = null;
  }, MODAL_EXIT_MS);
}

function uiConfirm({ title = "确认操作", message = "", confirmText = "确认", cancelText = "取消", danger = false } = {}) {
  return new Promise((resolve) => {
    const modal = $("confirmModal");
    $("confirmTitle").textContent = title;
    $("confirmMessage").textContent = message;
    const okBtn = $("confirmOk");
    const cancelBtn = $("confirmCancel");
    okBtn.textContent = confirmText;
    cancelBtn.textContent = cancelText;
    okBtn.className = "btn " + (danger ? "danger" : "primary");
    openModal(modal);

    const cleanup = (ans) => {
      closeModal(modal);
      okBtn.removeEventListener("click", onOk);
      cancelBtn.removeEventListener("click", onCancel);
      modal.removeEventListener("click", onBackdrop);
      document.removeEventListener("keydown", onKey);
      resolve(ans);
    };
    const onOk = () => cleanup(true);
    const onCancel = () => cleanup(false);
    const onBackdrop = (e) => { if (e.target === modal) cleanup(false); };
    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); cleanup(false); }
      if (e.key === "Enter") { e.preventDefault(); cleanup(true); }
    };

    okBtn.addEventListener("click", onOk);
    cancelBtn.addEventListener("click", onCancel);
    modal.addEventListener("click", onBackdrop);
    document.addEventListener("keydown", onKey);
    okBtn.focus();
  });
}

/* ------------------------------------------------------------------ 主题与最近目录 */

function applyTheme(theme) {
  const t = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", t);
  localStorage.setItem("mt.theme", t);
  $("themeIconSun").hidden = t !== "dark";
  $("themeIconMoon").hidden = t === "dark";
}

function getRecentDirs() {
  try {
    const raw = JSON.parse(localStorage.getItem("mt.recentDirs") || "[]");
    return Array.isArray(raw) ? raw : [];
  } catch (e) {
    return [];
  }
}

function pushRecentDir(dir) {
  if (!dir) return;
  const list = getRecentDirs().filter((x) => x !== dir);
  list.unshift(dir);
  localStorage.setItem("mt.recentDirs", JSON.stringify(list.slice(0, 6)));
}

function renderRecentMenu() {
  const menu = $("recentMenu");
  const list = getRecentDirs();
  menu.innerHTML = "";
  if (list.length) {
    list.forEach((p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "menu-item";
      const parts = p.split(/[\\/]/).filter(Boolean);
      const name = parts[parts.length - 1] || p;
      btn.innerHTML = `<span>${escapeHtml(name)}</span><small>${escapeHtml(p)}</small>`;
      btn.onclick = () => {
        menu.hidden = true;
        openDir(p);
      };
      menu.appendChild(btn);
    });
    const sep = document.createElement("div");
    sep.className = "menu-sep";
    menu.appendChild(sep);
  }
  const webBrowse = document.createElement("button");
  webBrowse.type = "button";
  webBrowse.className = "menu-item";
  webBrowse.innerHTML = "<span>使用页内目录浏览器…</span><small>适合远程桌面或无系统弹窗环境</small>";
  webBrowse.onclick = () => {
    menu.hidden = true;
    openBrowser();
  };
  menu.appendChild(webBrowse);
}

/* ------------------------------------------------------------------ 目录浏览 */

async function openBrowser(startPath) {
  openModal($("browseModal"));
  const d = await api("/api/drives");
  S.browse.drives = d.drives;
  await browseTo(startPath || S.dir || d.home);
}

async function browseTo(path) {
  let data;
  try {
    data = await api("/api/list?path=" + encodeURIComponent(path));
  } catch (e) {
    toast(String(e.message), "error");
    return;
  }
  S.browse.path = data.path;
  S.browse.parent = data.parent;
  $("browsePath").value = data.path;

  const dirs = $("browseDirs");
  dirs.innerHTML = "";
  if (!data.parent) {
    (S.browse.drives || []).forEach((d) => {
      dirs.appendChild(browseRow(d.name, "磁盘", "drive", () => browseTo(d.path)));
    });
  }
  data.dirs.forEach((d) => {
    dirs.appendChild(browseRow(d.name, d.images ? d.images + " 张图" : "", "", () => browseTo(d.path)));
  });
  if (!data.dirs.length && data.parent) {
    dirs.innerHTML += '<div class="bitem"><span class="muted">（没有子目录）</span></div>';
  }

  const imgs = $("browseImgs");
  imgs.innerHTML = "";
  data.images.forEach((f) => {
    imgs.appendChild(browseRow(f.name, Math.round(f.size / 1024) + " KB", "", null));
  });
  if (!data.images.length) imgs.innerHTML = '<div class="bitem"><span class="muted">（这个目录里没有图片）</span></div>';

  $("browseHint").textContent = data.images.length
    ? `此目录有 ${data.images.length} 张图片，可以直接使用`
    : "此目录没有图片，请进入子目录";
  $("browsePick").disabled = data.images.length === 0;
}

function browseRow(label, count, cls, onclick) {
  const div = document.createElement("div");
  div.className = "bitem" + (cls ? " " + cls : "");
  div.innerHTML = `<span class="n">${escapeHtml(label)}</span><span class="c">${escapeHtml(count || "")}</span>`;
  if (onclick) div.onclick = onclick;
  return div;
}

/* ------------------------------------------------------------------ 打开目录与页面列表 */

function pageBadge(p) {
  return p.rendered ? "out" : p.translated ? "tr" : p.boxes ? "ocr" : "";
}

function pageStatusText(p) {
  if (p.rendered) return "已成图";
  if (p.translated) return "已翻译";
  if (p.boxes) return "已识别";
  return "未处理";
}

function updateSidebarSummary() {
  const total = S.pages.length;
  const done = S.pages.filter((p) => p.rendered).length;
  $("pageCount").textContent = String(total);
  $("pageStats").textContent = total ? `${done}/${total} 成图` : "";
  $("sidebarProgress").style.width = total ? Math.round((done / total) * 100) + "%" : "0%";
}

function syncCurrentPageMeta() {
  if (!S.doc || !S.cur) return;
  const p = S.pages.find((x) => x.name === S.cur);
  if (!p) return;
  p.has_doc = true;
  p.boxes = S.doc.boxes.length;
  p.translated = S.doc.boxes.filter((b) => (b.tgt_text || "").trim()).length;
  p.lang = S.doc.lang || p.lang || "";
  if (typeof S.doc.rendered === "boolean") p.rendered = S.doc.rendered && S.outExists;
  updateSidebarSummary();
}

function filteredPages() {
  const q = (S.search || "").trim().toLowerCase();
  return S.pages.filter((p) => {
    if (q && !p.name.toLowerCase().includes(q)) return false;
    if (S.filter === "done") return !!p.rendered;
    if (S.filter === "todo") return !p.rendered;
    return true;
  });
}

let ctxPageName = null;

function closePageContextMenu() {
  const menu = $("pageContextMenu");
  if (menu) menu.hidden = true;
  ctxPageName = null;
  const list = $("pagelist");
  if (list) {
    list.querySelectorAll(".pageitem.ctx-open").forEach((el) => el.classList.remove("ctx-open"));
  }
}

function openPageContextMenu(e, pageName) {
  e.preventDefault();
  e.stopPropagation();
  const menu = $("pageContextMenu");
  if (!menu) return;
  $("recentMenu").hidden = true;
  $("runMenu").hidden = true;
  closePageContextMenu();

  // 一律基于完整 S.pages 切片，避免在搜索或筛选状态下漏掉后面的页面
  const idx = S.pages.findIndex((p) => p.name === pageName);
  if (idx < 0) return;

  const count = S.pages.length - idx;
  const head = $("pageCtxHead");
  if (head) {
    const label = `从第 ${idx + 1} 页（${pageName}）起 · 共 ${count} 页`;
    head.textContent = label;
    head.title = label;
  }

  ctxPageName = pageName;
  const list = $("pagelist");
  if (list) {
    const item = Array.from(list.querySelectorAll(".pageitem")).find((el) => el.dataset.name === pageName);
    if (item) item.classList.add("ctx-open");
  }

  menu.hidden = false;
  const rect = menu.getBoundingClientRect();
  const left = Math.max(8, Math.min(e.clientX, window.innerWidth - rect.width - 8));
  const top = Math.max(8, Math.min(e.clientY, window.innerHeight - rect.height - 8));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
}

function renderPageList() {
  closePageContextMenu();
  updateSidebarSummary();
  const sh = $("sidebarHint");
  if (sh) sh.hidden = !S.pages.length;
  const list = $("pagelist");
  list.innerHTML = "";
  const items = filteredPages();
  if (!items.length && S.pages.length) {
    list.innerHTML = '<div class="muted small" style="padding:16px;text-align:center;">没有匹配的页面</div>';
    return;
  }
  items.forEach((p) => {
    const idx = S.pages.indexOf(p);
    const div = document.createElement("div");
    div.className = "pageitem" + (S.cur === p.name ? " active" : "");
    div.dataset.name = p.name;
    const stc = pageBadge(p);
    const langTag = p.lang ? p.lang.toUpperCase() : "";
    const metaRight = p.boxes
      ? `${p.translated}/${p.boxes} 译`
      : pageStatusText(p);
    div.innerHTML = `
      <div class="pageitem-top">
        <span class="idx">${String(idx + 1).padStart(2, "0")}</span>
        <span class="nm" title="${escapeHtml(p.name)}">${escapeHtml(p.name)}</span>
        <span class="st ${stc}" title="${pageStatusText(p)}"></span>
      </div>
      <div class="pageitem-meta">
        <span>${escapeHtml(langTag || "待扫描")}</span>
        <span>${escapeHtml(metaRight)}</span>
      </div>`;
    div.onclick = () => loadPage(p.name);
    div.addEventListener("contextmenu", (e) => openPageContextMenu(e, p.name));
    list.appendChild(div);
  });
  updatePager();
}

function updatePager() {
  const total = S.pages.length;
  const idx = S.cur ? S.pages.findIndex((p) => p.name === S.cur) : -1;
  $("pagePos").textContent = total && idx >= 0 ? `${idx + 1} / ${total}` : "0 / 0";
  $("btnPrevPage").disabled = idx <= 0;
  $("btnNextPage").disabled = idx < 0 || idx >= total - 1;
}

async function openDir(dir, keepPage) {
  if (!dir) return;
  // 必须在覆盖 S.dir 之前保存：saveDoc 是按 S.dir 落盘的，
  // 先换 S.dir 再存，会把旧目录的页面文档写进新目录。
  if (!(await commitBeforeLeave())) return;
  if (S.dir && S.dir !== dir) {
    api("/api/flush", { dir: S.dir }).catch(() => {});
  }
  try {
    const data = await api("/api/open", { dir });
    S.dir = data.dir;
    S.outDir = data.out_dir;
    S.pages = data.pages;
    if (Array.isArray(data.warnings) && data.warnings.length) {
      toast("有页面数据读不动，已隔离留档：" + data.warnings[0], "error");
      console.warn("页面数据异常：", data.warnings);
    }
    $("dirInput").value = data.dir;
    pushRecentDir(data.dir);

    $("sidebarFoot").hidden = false;
    $("outDirText").textContent = "输出：" + data.out_dir;
    $("outDirText").title = data.out_dir;

    renderPageList();
    if (data.pages.length) {
      const target = keepPage && data.pages.some((p) => p.name === keepPage)
        ? keepPage
        : data.pages[0].name;
      await loadPage(target);
    } else {
      S.doc = null;
      S.cur = null;
      $("canvas").hidden = true;
      $("zoomHud").hidden = true;
      $("emptyHint").hidden = false;
      $("emptyHint").querySelector("h2").textContent = "这个目录里没有图片";
      $("emptyHint").querySelector("p").textContent = "支持 jpg / png / webp / bmp / tif 格式。";
      showInspector();
    }
    await refreshHealth();
    await refreshGlossary();   // 换目录后顶栏徽标要跟着换，否则显示的是上一本书的条数
  } catch (e) {
    toast(String(e.message), "error");
  }
}

async function refreshHealth() {
  try {
    const h = await api("/api/health");
    const ver = $("brandVer");
    if (ver && h.version) ver.textContent = "v" + h.version;
    $("settingsBadge").hidden = !!h.api_configured;
    if (!h.api_configured && !$("jobPill").classList.contains("running")) {
      setJobPill("未配置 API Key", "error");
    } else if (h.api_configured && !$("jobPill").classList.contains("running")) {
      setJobPill(h.model ? `${h.model} · 就绪` : "就绪", "");
    }
    return h;
  } catch (e) {
    return null;
  }
}

/* ------------------------------------------------------------------ 页面加载与画布缩放 */

/* 换页 / 换目录之前的「先存再走」。返回 false 表示不该继续（用户取消或保存失败）。 */

async function commitBeforeLeave() {
  if (!S.dirty || !S.doc) return true;
  if (await saveDoc()) return true;
  if (!S.saveConflict) return false;   // 普通失败：停在原地，别把改动带走
  // 冲突：磁盘上是别的窗口写的更新版本。给一条明确的出路，
  // 否则用户会卡在「每次翻页都保存失败」的死循环里。
  const go = await uiConfirm({
    title: "这一页在别处被改过",
    message: "磁盘上的版本比你看到的更新（可能是另一个窗口改的）。继续会丢弃你尚未保存的改动，载入磁盘上的最新内容。",
    confirmText: "丢弃我的改动",
    danger: true,
  });
  if (!go) return false;
  S.dirty = false;
  S.saveConflict = false;
  return true;
}

async function loadPage(name, prepare) {
  if (!name || !S.dir) return;
  // 翻页前先把没保存的改动落盘：自动渲染关掉时，Ctrl+S 之前按 PageDown
  // 就是整页改动全丢，而且没有任何提示。
  if (!(await commitBeforeLeave())) return;
  cancelAutoRender();
  // 上一页的半截操作不能带到新页上：拖文字区的 window 监听、钢笔没画完的路径
  abortAreaDrag();
  if (S.addMode) setAddMode(false);
  try {
    S.cur = name;
    S.peeking = false;
    renderPageList();
    const q = `/api/page?dir=${encodeURIComponent(S.dir)}&name=${encodeURIComponent(name)}&prepare=${prepare ? 1 : 0}`;
    const data = await api(q);
    applyPagePayload(data);
  } catch (e) {
    toast(String(e.message), "error");
  }
}

function applyPagePayload(data) {
  S.doc = data.doc;
  S.areas = data.areas || {};
  S.outExists = !!data.out_exists;
  S.outVersion = data.version || 0;
  S.fonts = data.fonts || [];
  S.sel = null;
  S.selSet.clear();
  S.dirty = false;
  S.saveConflict = false;
  syncCurrentPageMeta();
  renderPageList();
  fillFontOptions();
  drawCanvas();
  showInspector();
  updatePeekButton();
}

function imgUrl(kind) {
  const v = kind === "out" ? S.outVersion : 0;
  return `/api/img?dir=${encodeURIComponent(S.dir)}&name=${encodeURIComponent(S.cur)}&kind=${kind}&v=${v}`;
}

function computeFitScale() {
  if (!S.doc || !S.doc.width || !S.doc.height) return 1;
  const wrap = $("canvasWrap");
  const availW = Math.max(160, wrap.clientWidth - 48);
  const availH = Math.max(160, wrap.clientHeight - 88);
  return Math.max(0.15, Math.min(availW / S.doc.width, availH / S.doc.height, 1.5));
}

function applyCanvasZoom() {
  if (!S.doc || !S.doc.width || !S.doc.height) return;
  if (S.zoomMode === "fit") {
    S.zoom = computeFitScale();
  }
  const c = $("canvas");
  c.style.width = Math.max(40, Math.round(S.doc.width * S.zoom)) + "px";
  c.style.height = Math.max(40, Math.round(S.doc.height * S.zoom)) + "px";
  $("zoomLabel").textContent = Math.round(S.zoom * 100) + "%";
}

function setZoom(newZoom, anchorEvent) {
  if (!S.doc) return;
  const wrap = $("canvasWrap");
  const oldZoom = S.zoom;
  const clamped = Math.max(0.15, Math.min(4.0, newZoom));
  S.zoomMode = "manual";
  S.zoom = clamped;

  let relX = 0.5;
  let relY = 0.5;
  let clientOffsetX = wrap.clientWidth / 2;
  let clientOffsetY = wrap.clientHeight / 2;
  if (anchorEvent) {
    const cr = $("canvas").getBoundingClientRect();
    const wr = wrap.getBoundingClientRect();
    if (cr.width > 0 && cr.height > 0) {
      relX = (anchorEvent.clientX - cr.left) / cr.width;
      relY = (anchorEvent.clientY - cr.top) / cr.height;
      clientOffsetX = anchorEvent.clientX - wr.left;
      clientOffsetY = anchorEvent.clientY - wr.top;
    }
  }

  applyCanvasZoom();

  if (anchorEvent && Math.abs(clamped - oldZoom) > 1e-4) {
    const cr = $("canvas").getBoundingClientRect();
    const wr = wrap.getBoundingClientRect();
    const targetLeft = wrap.scrollLeft + (cr.left - wr.left) + relX * cr.width - clientOffsetX;
    const targetTop = wrap.scrollTop + (cr.top - wr.top) + relY * cr.height - clientOffsetY;
    wrap.scrollLeft = targetLeft;
    wrap.scrollTop = targetTop;
  }
}

function updateModeButtons() {
  document.querySelectorAll(".segbtn[data-mode]").forEach((b) => {
    b.classList.toggle("active", b.dataset.mode === S.mode);
  });
  updatePeekButton();
}

function updatePeekButton() {
  const btn = $("btnPeek");
  if (!btn) return;
  btn.disabled = !S.doc || !S.outExists;
  const label = S.mode === "out" ? "按住临时看原图（或按住 Space）" : "按住临时看成图（或按住 Space）";
  btn.title = label;
  btn.setAttribute("aria-label", label);
  const span = btn.querySelector("span");
  if (span) {
    span.textContent = S.mode === "out" ? "按住看原图" : "按住看成图";
  }
  btn.classList.toggle("on", S.peeking);
}

function drawCanvas() {
  if (!S.doc) {
    $("canvas").hidden = true;
    $("zoomHud").hidden = true;
    return;
  }
  $("emptyHint").hidden = true;
  $("canvas").hidden = false;
  $("zoomHud").hidden = false;

  let want = S.mode === "out" && S.outExists ? "out" : "orig";
  if (S.peeking && S.outExists) {
    want = want === "out" ? "orig" : "out";
  }
  $("pageImg").src = imgUrl(want);
  $("overlay").setAttribute("viewBox", `0 0 ${S.doc.width} ${S.doc.height}`);
  $("overlay").classList.toggle("overlay-hidden", !S.showOverlay && !S.addMode);
  applyCanvasZoom();
  drawOverlay();
}

function drawOverlay() {
  const svg = $("overlay");
  svg.innerHTML = "";
  if (!S.doc) return;
  const ns = "http://www.w3.org/2000/svg";
  const fontSize = Math.max(16, Math.round((S.doc.width || 900) / 46));

  S.doc.boxes.forEach((b) => {
    const pts = b.polygon.map((p) => p.join(",")).join(" ");
    const poly = document.createElementNS(ns, "polygon");
    poly.setAttribute("points", pts);
    let cls = "poly";
    if (!b.enabled) cls += " off";
    else if (b.kind === "sfx") cls += " sfx";
    else if (b.kind === "free") cls += " free";
    if (S.selSet.has(b.id)) cls += " sel";
    poly.setAttribute("class", cls);
    svg.appendChild(poly);

    const hit = document.createElementNS(ns, "polygon");
    hit.setAttribute("points", pts);
    hit.setAttribute("class", "hit");
    hit.style.pointerEvents = S.addMode ? "none" : "all";
    hit.onclick = (ev) => {
      ev.stopPropagation();
      selectBox(b.id, ev.ctrlKey || ev.metaKey || ev.shiftKey);
    };
    svg.appendChild(hit);

    const xs = b.polygon.map((p) => p[0]);
    const ys = b.polygon.map((p) => p[1]);
    const t = document.createElementNS(ns, "text");
    t.setAttribute("x", Math.min(...xs) + 3);
    t.setAttribute("y", Math.max(fontSize, Math.min(...ys) - 4));
    t.setAttribute("class", "lbl");
    t.style.fontSize = fontSize + "px";
    const suffix = b.kind === "sfx" ? " 拟" : b.kind === "free" ? " 建" : !b.enabled ? " 略" : "";
    t.textContent = "#" + b.id + suffix;
    svg.appendChild(t);
  });
  drawTextArea();
}

/* --------------------------------------------------- 文字区域（可拖动缩放） */

const HANDLE_DIRS = ["nw", "n", "ne", "e", "se", "s", "sw", "w"];
const HANDLE_CURSOR = {
  nw: "nwse-resize", n: "ns-resize", ne: "nesw-resize", e: "ew-resize",
  se: "nwse-resize", s: "ns-resize", sw: "nesw-resize", w: "ew-resize",
};
let areaEls = null;
// 正在拖的手柄：{abort()} 摘掉 window 上的 pointermove/pointerup。
// 不摘的话，拖到一半翻页，闭包里的 b 还指着旧页的框，onMove 会往新页同 id 的
// 框上写 area，onUp 还会对新页做一次多余的保存+渲染。
let areaDragAbort = null;

function abortAreaDrag() {
  if (!areaDragAbort) return;
  try { areaDragAbort(); } catch (e) { /* 已经收尾过了 */ }
  areaDragAbort = null;
}

function areaOf(b) {
  if (!b) return null;
  const a = b.style && b.style.area;
  if (Array.isArray(a) && a.length === 4) return a.map(Number);
  const s = S.areas && S.areas[String(b.id)];
  return Array.isArray(s) && s.length === 4 ? s.map(Number) : null;
}

function docPoint(e) {
  const r = $("canvas").getBoundingClientRect();
  return [
    ((e.clientX - r.left) / r.width) * S.doc.width,
    ((e.clientY - r.top) / r.height) * S.doc.height,
  ];
}

// 框的外接矩形 [minX, minY, maxX, maxY]，框选用它做相交判断：
// 不要求整框落在选框里，扫过就算选中，斜着拖一排气泡时更好用。
function boxBBox(b) {
  const xs = b.polygon.map((p) => p[0]);
  const ys = b.polygon.map((p) => p[1]);
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)];
}

function handleXY(a, dir) {
  const [x, y, w, h] = a;
  const cx = x + w / 2, cy = y + h / 2;
  const nx = dir.includes("w") ? x : dir.includes("e") ? x + w : cx;
  const ny = dir.includes("n") ? y : dir.includes("s") ? y + h : cy;
  return [nx, ny];
}

function syncAreaEls(a) {
  if (!areaEls) return;
  const [x, y, w, h] = a;
  const { rect, handles, hs, dimLbl } = areaEls;
  rect.setAttribute("x", x);
  rect.setAttribute("y", y);
  rect.setAttribute("width", w);
  rect.setAttribute("height", h);
  HANDLE_DIRS.forEach((dir) => {
    const [cx, cy] = handleXY(a, dir);
    const hr = handles[dir];
    hr.setAttribute("x", cx - hs / 2);
    hr.setAttribute("y", cy - hs / 2);
    hr.setAttribute("width", hs);
    hr.setAttribute("height", hs);
  });
  if (dimLbl) {
    dimLbl.setAttribute("x", x);
    dimLbl.setAttribute("y", y + h + Math.max(14, Math.round(S.doc.width / 65)));
    dimLbl.textContent = `${Math.round(w)} × ${Math.round(h)}`;
  }
}

function drawTextArea() {
  areaEls = null;
  if (!S.doc || S.sel == null || S.addMode) return;
  // 多选时不显示文字区把手：一次只精修一个框，把手压在锚点框中心还会
  // 抢走「从这里再拖一次框选」的那一下
  if (S.selSet.size > 1) return;
  const b = S.doc.boxes.find((x) => x.id === S.sel);
  if (!b) return;
  const a = areaOf(b);
  if (!a) return;

  const svg = $("overlay");
  const ns = "http://www.w3.org/2000/svg";
  const rect = document.createElementNS(ns, "rect");
  rect.setAttribute("class", "tarea");
  rect.style.pointerEvents = "all";
  rect.style.cursor = "move";
  rect.addEventListener("pointerdown", (e) => {
    // 文字区压在框上面，选中框的中心点其实是这个把手。Ctrl/Shift 点击是用来
    // 加减选的，这时候别启动拖动，交给下面的 click 去切换选中状态。
    if (e.ctrlKey || e.metaKey || e.shiftKey) return;
    startAreaDrag(e, "move");
  });
  rect.addEventListener("click", (e) => {
    if (e.ctrlKey || e.metaKey || e.shiftKey) {
      e.stopPropagation();
      selectBox(b.id, true);
    }
  });
  svg.appendChild(rect);

  const hs = Math.max(8, Math.round((S.doc.width || 900) / 100));
  const handles = {};
  HANDLE_DIRS.forEach((dir) => {
    const hr = document.createElementNS(ns, "rect");
    hr.setAttribute("class", "handle");
    hr.style.cursor = HANDLE_CURSOR[dir];
    hr.addEventListener("pointerdown", (e) => startAreaDrag(e, dir));
    svg.appendChild(hr);
    handles[dir] = hr;
  });

  const dimLbl = document.createElementNS(ns, "text");
  dimLbl.setAttribute("class", "lbl");
  dimLbl.style.fontSize = Math.max(11, Math.round((S.doc.width || 900) / 76)) + "px";
  dimLbl.style.display = "none";
  svg.appendChild(dimLbl);

  areaEls = { rect, handles, hs, dimLbl };
  syncAreaEls(a);
}

function startAreaDrag(ev, dir) {
  if (!S.doc || S.sel == null) return;
  const b = S.doc.boxes.find((x) => x.id === S.sel);
  if (!b) return;
  const a0 = areaOf(b);
  if (!a0) return;
  ev.preventDefault();
  ev.stopPropagation();

  const p0 = docPoint(ev);
  const orig = a0.slice();
  const MIN = 12;
  let moved = false;
  if (areaEls && areaEls.dimLbl) areaEls.dimLbl.style.display = "block";

  const onMove = (e) => {
    const p = docPoint(e);
    const dx = p[0] - p0[0], dy = p[1] - p0[1];
    if (Math.abs(dx) + Math.abs(dy) > 1) moved = true;
    let [x, y, w, h] = orig;
    if (dir === "move") {
      x += dx; y += dy;
    } else {
      if (dir.includes("w")) { x = orig[0] + dx; w = orig[2] - dx; }
      if (dir.includes("e")) { w = orig[2] + dx; }
      if (dir.includes("n")) { y = orig[1] + dy; h = orig[3] - dy; }
      if (dir.includes("s")) { h = orig[3] + dy; }
      if (w < MIN) { w = MIN; if (dir.includes("w")) x = orig[0] + orig[2] - MIN; }
      if (h < MIN) { h = MIN; if (dir.includes("n")) y = orig[1] + orig[3] - MIN; }
    }
    const na = [Math.round(x), Math.round(y), Math.round(w), Math.round(h)];
    b.style = b.style || {};
    b.style.area = na;
    S.areas[String(b.id)] = na;
    syncAreaEls(na);
    updateAreaHint();
  };

  const onUp = async () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    areaDragAbort = null;
    if (areaEls && areaEls.dimLbl) areaEls.dimLbl.style.display = "none";
    if (!moved) return;
    S.dirty = true;
    try {
      if (!(await saveDoc())) return;
      const hasText = S.doc.boxes.some((x) => x.enabled && (x.tgt_text || "").trim());
      if (hasText) await quickRender();
    } catch (e) {
      toast(String(e.message), "error");
    }
  };

  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
  areaDragAbort = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    if (areaEls && areaEls.dimLbl) areaEls.dimLbl.style.display = "none";
  };
}

function updateAreaHint() {
  const el = $("areaHint");
  const resetBtn = $("btnResetArea");
  if (!el) return;
  const b = S.doc && S.sel != null ? S.doc.boxes.find((x) => x.id === S.sel) : null;
  const a = areaOf(b);
  if (!a) {
    el.textContent = "-";
    if (resetBtn) resetBtn.hidden = true;
    return;
  }
  const manual = !!(b.style && b.style.area);
  el.textContent = `${a[2]}×${a[3]}` + (manual ? " · 手动" : " · 自动");
  if (resetBtn) resetBtn.hidden = !manual;
}

function selectBox(id, additive) {
  if (id == null) {
    S.selSet.clear();
    S.sel = null;
  } else if (additive) {
    // Ctrl / Shift + 点击：在已有选择上加一个或减一个，方便框选后再手工微调
    if (S.selSet.has(id)) {
      S.selSet.delete(id);
      if (S.sel === id) S.sel = S.selSet.size ? Array.from(S.selSet).pop() : null;
    } else {
      S.selSet.add(id);
      S.sel = id;
    }
  } else {
    S.selSet.clear();
    S.selSet.add(id);
    S.sel = id;
  }
  drawOverlay();
  showInspector();
}

function setSelection(ids) {
  S.selSet = new Set(ids);
  S.sel = S.selSet.size ? Array.from(S.selSet)[0] : null;
  drawOverlay();
  showInspector();
}

function selectedBoxes() {
  if (!S.doc) return [];
  return S.doc.boxes.filter((b) => S.selSet.has(b.id));
}

function stepBox(delta) {
  if (!S.doc || !S.doc.boxes.length) return;
  const boxes = S.doc.boxes;
  if (S.sel == null) {
    selectBox(delta > 0 ? boxes[0].id : boxes[boxes.length - 1].id);
    return;
  }
  const idx = boxes.findIndex((b) => b.id === S.sel);
  if (idx < 0) return;
  const next = (idx + delta + boxes.length) % boxes.length;
  selectBox(boxes[next].id);
}

/* ------------------------------------------------------------------ 检查器与概览 */

function fillFontOptions() {
  const sel = $("fFont");
  const cur = sel.value;
  sel.innerHTML = '<option value="">跟随全局</option>';
  (S.fonts || []).forEach((n) => {
    const o = document.createElement("option");
    o.value = n;
    o.textContent = n;
    sel.appendChild(o);
  });
  sel.value = cur || "";
}

function showInspector() {
  const empty = $("editorEmpty");
  const overview = $("editorOverview");
  const body = $("editorBody");
  if (!S.doc) {
    empty.hidden = false;
    overview.hidden = true;
    body.hidden = true;
    return;
  }
  const b = S.sel != null ? S.doc.boxes.find((x) => x.id === S.sel) : null;
  // 框选出一堆框时，精修面板没有意义（一次只能改一个）；改显示「已选 N 个」的批量操作条
  if (selectedBoxes().length > 1) {
    empty.hidden = true;
    overview.hidden = false;
    body.hidden = true;
    renderOverview();
    return;
  }
  if (!b) {
    empty.hidden = true;
    overview.hidden = false;
    body.hidden = true;
    renderOverview();
    return;
  }
  empty.hidden = true;
  overview.hidden = true;
  body.hidden = false;
  populateBoxEditor(b);
}

function renderOverview() {
  if (!S.doc) return;
  $("ovPageName").textContent = S.doc.page;
  $("ovLang").textContent = S.doc.lang ? S.doc.lang.toUpperCase() : "未识别";
  const total = S.doc.boxes.length;
  const enabled = S.doc.boxes.filter((b) => b.enabled).length;
  const translated = S.doc.boxes.filter((b) => (b.tgt_text || "").trim()).length;
  $("ovMeta").textContent = `${S.doc.width} × ${S.doc.height} px · 共 ${total} 框 · ${enabled} 启用 · ${translated} 已译`;
  // 页面级 warnings（「未检测到任何文字区域」之类）以前只写进 JSON，界面上看不到
  const warns = (S.doc.warnings || []).filter(Boolean);
  const warnEl = $("ovWarn");
  if (warnEl) {
    warnEl.hidden = !warns.length;
    warnEl.textContent = warns.join(" · ");
    warnEl.title = warns.join("\n");
  }
  $("boxListCount").textContent = `${total} 项`;

  const picked = selectedBoxes();
  const multi = $("multiSel");
  if (multi) {
    multi.hidden = picked.length < 2;
    if (picked.length >= 2) {
      $("multiSelCount").textContent = `已选中 ${picked.length} 个文本框`;
    }
  }

  const list = $("boxList");
  list.innerHTML = "";
  if (!total) {
    list.innerHTML = '<div class="muted small" style="padding:18px 8px;text-align:center;">本页暂未检测到文本框，可按 <b>N</b> 手动补框。</div>';
    return;
  }

  S.doc.boxes.forEach((b) => {
    const card = document.createElement("div");
    card.className = "box-card" + (b.enabled ? "" : " disabled") + (S.selSet.has(b.id) ? " on" : "");
    const kindCls = b.kind === "sfx" ? "sfx" : b.kind === "free" ? "free" : "";
    const kindTxt = KIND_LABELS[b.kind] || b.kind;
    const tgt = (b.tgt_text || "").trim() || (b.enabled ? "（待翻译）" : "（已跳过）");
    const src = (b.src_text || "").trim() || "（无原文）";
    card.innerHTML = `
      <span class="box-card-id">#${b.id}</span>
      <div class="box-card-body">
        <div class="box-card-top">
          <span class="kind-tag ${kindCls}">${escapeHtml(kindTxt)}</span>
          <label class="switch-inline" title="切换是否处理">
            <input type="checkbox" ${b.enabled ? "checked" : ""}>
            <span class="switch-track"><span class="switch-thumb"></span></span>
          </label>
        </div>
        <div class="box-card-txt">${escapeHtml(tgt)}</div>
        <div class="box-card-src">${escapeHtml(src)}</div>
      </div>`;
    const chk = card.querySelector('input[type="checkbox"]');
    chk.closest("label").addEventListener("click", (e) => e.stopPropagation());
    chk.addEventListener("change", async () => {
      b.enabled = chk.checked;
      card.classList.toggle("disabled", !b.enabled);
      drawOverlay();
      if (await saveDoc()) scheduleAutoRender(300);
    });
    card.addEventListener("click", (e) => selectBox(b.id, e.ctrlKey || e.metaKey || e.shiftKey));
    list.appendChild(card);
  });
}

function populateBoxEditor(b) {
  $("boxIdBadge").textContent = `#${b.id}`;
  $("boxKindPill").textContent = KIND_LABELS[b.kind] || b.kind;
  $("fKind").value = b.kind;
  $("fEnabled").checked = !!b.enabled;
  $("fSrc").value = b.src_text || "";
  $("fTgt").value = b.tgt_text || "";
  $("btnRetrans").disabled = !(b.src_text || "").trim();
  setDirSeg((b.style && b.style.direction) || "h");

  const sz = (b.style && b.style.size) || 0;
  S.sizeAuto = sz <= 0;
  $("fSize").value = sz || b.fit_size || "";
  syncSizeAuto();

  const align = (b.style && b.style.align) || "center";
  setAlignSeg(align);

  $("fInset").value = (b.style && b.style.inset != null) ? b.style.inset : 0.1;
  $("fSpacing").value = (b.style && b.style.line_spacing) || 1.12;
  $("fDx").value = (b.style && b.style.dx) || 0;
  $("fDy").value = (b.style && b.style.dy) || 0;
  $("fFont").value = (b.style && b.style.font) || "";
  const col = (b.style && b.style.color) || [0, 0, 0];
  const hex = rgbToHex(col);
  $("fColor").value = hex;
  $("fColorHex").textContent = hex.toUpperCase();
  $("fBgAuto").checked = !b.bg;
  $("fBg").value = b.bg ? rgbToHex(b.bg) : "#ffffff";
  $("fBg").disabled = !b.bg;
  updateAreaHint();
  syncTweakDot(b);

  const r = b.polygon.reduce(
    (a, p) => [Math.min(a[0], p[0]), Math.min(a[1], p[1]), Math.max(a[2], p[0]), Math.max(a[3], p[1])],
    [1e9, 1e9, 0, 0]
  );
  $("boxMeta").textContent =
    `坐标 (${Math.round(r[0])}, ${Math.round(r[1])}) · 气泡 ${Math.round(r[2] - r[0])}×${Math.round(r[3] - r[1])} · 状态 ${b.status || "-"}` +
    (b.note ? ` · ${b.note}` : "");
}

function setDirSeg(dir) {
  const d = dir === "v" ? "v" : "h";
  $("fDirSeg").dataset.value = d;
  $("fDirSeg").querySelectorAll(".segbtn").forEach((b) => {
    b.classList.toggle("active", b.dataset.dir === d);
  });
  const hint = $("dirHint");
  if (hint) {
    hint.hidden = d !== "v";
    hint.textContent = d === "v" ? "竖排每列至少 2 字，译文按回车强制起新列" : "";
  }
}

function setAlignSeg(align) {
  const a = ["left", "center", "right"].includes(align) ? align : "center";
  $("fAlign").value = a;
  $("fAlignSeg").dataset.value = a;
  $("fAlignSeg").querySelectorAll(".segbtn").forEach((b) => {
    b.classList.toggle("active", b.dataset.align === a);
  });
}

function syncSizeAuto() {
  const inp = $("fSize");
  const btn = $("btnSizeAuto");
  const b = S.doc && S.sel != null ? S.doc.boxes.find((x) => x.id === S.sel) : null;
  const fit = b ? (b.fit_size || 0) : 0;
  inp.classList.toggle("auto", !!S.sizeAuto);
  if (btn) btn.classList.toggle("on", !!S.sizeAuto);
  inp.placeholder = S.sizeAuto ? "自动" : "";
  inp.title = S.sizeAuto
    ? ("自动适配" + (fit ? `（当前 ${fit}px，直接改数字即固定字号）` : "（渲染后显示实际字号）"))
    : "固定像素字号，多个框填相同数字即可对齐大小";
}

function applyAreas(r) {
  if (!r || !r.areas || !S.doc) return;
  Object.assign(S.areas, r.areas);
  updateAreaHint();
}

function applySizes(r) {
  if (!r || !r.sizes || !S.doc) return;
  Object.entries(r.sizes).forEach(([id, sz]) => {
    const b = S.doc.boxes.find((x) => String(x.id) === String(id));
    if (b) b.fit_size = sz;
  });
  if (S.sizeAuto && S.sel != null) {
    const cur = S.doc.boxes.find((x) => x.id === S.sel);
    if (cur && cur.fit_size) $("fSize").value = cur.fit_size;
    syncSizeAuto();
  }
}

function rgbToHex(c) {
  return "#" + c.slice(0, 3).map((v) => Math.max(0, Math.min(255, v | 0)).toString(16).padStart(2, "0")).join("");
}

function hexToRgb(h) {
  const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(h || "");
  return m ? [parseInt(m[1], 16), parseInt(m[2], 16), parseInt(m[3], 16)] : [0, 0, 0];
}

function syncTweakDot(b) {
  const dot = $("tweakDot");
  if (!dot) return;
  if (!b) {
    dot.hidden = true;
    return;
  }
  const st = b.style || {};
  const inset = st.inset != null ? st.inset : 0.1;
  const spacing = st.line_spacing || 1.12;
  const col = st.color || [0, 0, 0];
  const changed = Math.abs(inset - 0.1) > 1e-4 ||
    Math.abs(spacing - 1.12) > 1e-4 ||
    (st.dx || 0) !== 0 ||
    (st.dy || 0) !== 0 ||
    col[0] !== 0 || col[1] !== 0 || col[2] !== 0 ||
    !!b.bg;
  dot.hidden = !changed;
}

function applyEditor(silent) {
  if (!S.doc || S.sel == null) return;
  const b = S.doc.boxes.find((x) => x.id === S.sel);
  if (!b) return;
  b.kind = $("fKind").value;
  $("boxKindPill").textContent = KIND_LABELS[b.kind] || b.kind;
  b.enabled = $("fEnabled").checked;
  b.src_text = $("fSrc").value;
  b.tgt_text = $("fTgt").value;
  b.style = b.style || {};
  b.style.direction = $("fDirSeg").dataset.value || "h";
  b.style.size = S.sizeAuto ? 0 : (parseInt($("fSize").value || "0", 10) || 0);
  b.style.align = $("fAlign").value || "center";
  b.style.inset = parseFloat($("fInset").value || "0.1");
  b.style.line_spacing = parseFloat($("fSpacing").value || "1.12");
  b.style.dx = parseInt($("fDx").value || "0", 10) || 0;
  b.style.dy = parseInt($("fDy").value || "0", 10) || 0;
  b.style.font = $("fFont").value || "";
  b.style.color = hexToRgb($("fColor").value);
  $("fColorHex").textContent = $("fColor").value.toUpperCase();
  b.bg = $("fBgAuto").checked ? null : hexToRgb($("fBg").value);
  syncTweakDot(b);
  S.dirty = true;
  drawOverlay();
  if (!silent) scheduleAutoRender();
}

/* ------------------------------------------------------------- 自动渲染 */

let autoTimer = null;
let autoBusy = false;

function autoRenderOn() {
  const el = $("chkAutoRender");
  return !!el && el.checked;
}

function scheduleAutoRender(delay) {
  if (!autoRenderOn() || !S.doc) return;
  clearTimeout(autoTimer);
  autoTimer = setTimeout(runAutoRender, delay == null ? 700 : delay);
}

function cancelAutoRender() {
  clearTimeout(autoTimer);
  autoTimer = null;
}

async function runAutoRender() {
  autoTimer = null;
  if (!autoRenderOn() || !S.doc || !S.cur || S.addMode) return;
  if ($("jobPill").classList.contains("running")) return;
  const hasActive = S.doc.boxes.some((b) => b.enabled && (b.tgt_text || "").trim());
  if (!hasActive && !S.outExists && !S.doc.rendered) return;
  if (autoBusy) {
    scheduleAutoRender(300);
    return;
  }
  autoBusy = true;
  try {
    if (!(await saveDoc())) return;
    const r = await api("/api/page/render", { dir: S.dir, name: S.cur });
    S.outExists = true;
    S.outVersion = r.version;
    S.doc.rendered = !!r.rendered;
    if (r && typeof r.updated_at === "number") S.doc.updated_at = r.updated_at;
    applySizes(r);
    applyAreas(r);
    if (r.rendered && S.mode !== "out") {
      S.mode = "out";
      updateModeButtons();
    }
    drawCanvas();
    const p = S.pages.find((x) => x.name === S.cur);
    if (p) {
      const before = pageBadge(p);
      p.rendered = !!r.rendered;
      if (pageBadge(p) !== before) renderPageList();
      else updateSidebarSummary();
    }
  } catch (e) {
    toast(String(e.message), "error");
  } finally {
    autoBusy = false;
  }
}

let saveChain = Promise.resolve(true);

async function _saveDocOnce() {
  if (!S.doc) return false;
  S.saveConflict = false;
  // 任务线程正在逐页写同一份 JSON，这时候保存就是两边互相覆盖
  if (S.jobRunning) {
    toast("批量任务运行中，改动暂不保存", "error");
    return false;
  }
  applyEditor(true);
  try {
    const r = await api("/api/page/save", { dir: S.dir, doc: S.doc });
    // 后端每次保存都会推进 updated_at（乐观锁的版本号），前端得跟上，
    // 否则下一次保存会拿着旧版本号跟自己刚写的内容打架，一路 409。
    if (r && typeof r.updated_at === "number") S.doc.updated_at = r.updated_at;
  } catch (e) {
    S.saveConflict = e && e.status === 409;
    toast("保存失败：" + e.message, "error");
    return false;
  }
  S.dirty = false;
  const p = S.pages.find((x) => x.name === S.cur);
  if (p) {
    const before = pageBadge(p);
    p.boxes = S.doc.boxes.length;
    p.translated = S.doc.boxes.filter((b) => (b.tgt_text || "").trim()).length;
    if (pageBadge(p) !== before) renderPageList();
    else updateSidebarSummary();
  }
  return true;
}

function saveDoc() {
  saveChain = saveChain.catch(() => false).then(() => _saveDocOnce());
  return saveChain;
}

/* ------------------------------------------------------------------ 操作 */

async function renderCurrent(opts = {}) {
  if (!S.doc) return false;
  cancelAutoRender();
  try {
    if (!(await saveDoc())) return false;
    const r = await api("/api/page/render", { dir: S.dir, name: S.cur, flush: !opts.silent });
    S.outExists = true;
    S.outVersion = r.version;
    S.doc.rendered = !!r.rendered;
    if (r && typeof r.updated_at === "number") S.doc.updated_at = r.updated_at;
    applySizes(r);
    applyAreas(r);
    S.mode = "out";
    updateModeButtons();
    drawCanvas();
    if (!opts.silent) toast("已渲染并保存 " + S.cur, "done");
    const p = S.pages.find((x) => x.name === S.cur);
    if (p) {
      p.rendered = !!r.rendered;
      renderPageList();
    }
    return true;
  } catch (e) {
    toast(String(e.message), "error");
    return false;
  }
}

async function quickRender() {
  if (!S.doc || !S.cur) return false;
  cancelAutoRender();
  const hasText = S.doc.boxes.some((b) => b.enabled && (b.tgt_text || "").trim());
  if (!hasText) {
    toast("这一页还没有译文，先翻译或手填译文", "error");
    return false;
  }
  try {
    if (!(await saveDoc())) return false;
    const r = await api("/api/page/render", { dir: S.dir, name: S.cur });
    S.outExists = true;
    S.outVersion = r.version;
    S.doc.rendered = !!r.rendered;
    if (r && typeof r.updated_at === "number") S.doc.updated_at = r.updated_at;
    applySizes(r);
    applyAreas(r);
    S.mode = "out";
    updateModeButtons();
    drawCanvas();
    const p = S.pages.find((x) => x.name === S.cur);
    if (p) {
      p.rendered = !!r.rendered;
      renderPageList();
    }
    return true;
  } catch (e) {
    toast(String(e.message), "error");
    return false;
  }
}

async function redetect() {
  if (!S.cur) return;
  const hasZh = !!(S.doc && S.doc.boxes.some((b) => (b.tgt_text || "").trim()));
  if (S.dirty || hasZh) {
    const ok = await uiConfirm({
      title: "重新检测本页",
      message: "重新检测会重建本页全部文本框，并清空现有的原文与译文，成图也会重置为原图。此操作不可撤销。",
      confirmText: "继续检测",
      danger: true,
    });
    if (!ok) return;
  }
  setJobPill("正在识别当前页…", "running", 40);
  try {
    const d = await api("/api/page/detect", { dir: S.dir, name: S.cur });
    applyPagePayload(d);
    // 框和译文都换了，磁盘上那张成图（如果存在）已经过期——
    // 不重渲染的话，用户切到「成图」看到的还是旧的，导出也是旧的。
    await renderCurrent({ silent: true });
    setJobPill("本页识别完成", "done");
    toast("本页重新检测完成，成图已重置为原图", "done");
  } catch (e) {
    setJobPill("识别失败", "error");
    toast(String(e.message), "error");
  }
}

/* 只重跑本页 OCR：不重新检测气泡框，用户补的框和位置全部保留。
   和「重新检测」（redetect，会重建全部框）分开，避免重识别文字时把手工框冲掉。 */
async function reocrPage() {
  if (!S.cur) return;
  const name = S.cur;
  const n = (S.doc && S.doc.boxes ? S.doc.boxes.length : 0);
  if (!n) {
    toast("本页还没有文本框，先点「重新检测」", "error");
    return;
  }
  setJobPill("正在重识别文字…", "running", 40);
  try {
    // 先把编辑器里未保存的改动手动存掉，否则服务端读盘会用旧数据
    if (!(await saveDoc())) {
      setJobPill("保存失败", "error");
      return;
    }
    const d = await api("/api/page/ocr-all", { dir: S.dir, name });
    applyPagePayload(d);
    await renderCurrent({ silent: true });
    setJobPill("文字已重识别", "done");
    toast(`已重跑 ${n} 个框的识别，气泡框和位置没动`, "done");
  } catch (e) {
    setJobPill("识别失败", "error");
    toast(String(e.message), "error");
  }
}

async function translateCurrent() {
  if (!S.cur) return;
  const name = S.cur;
  try {
    if (!(await saveDoc())) return;
    await api("/api/run", { dir: S.dir, pages: [name], mode: "translate" });
    waitJob(async () => {
      await loadPage(name);
      await quickRender();
    });
  } catch (e) {
    toast(String(e.message), "error");
  }
}

async function runBatch(mode) {
  if (!S.dir) {
    toast("请先打开一个漫画图片目录", "error");
    return;
  }
  if (!(await commitBeforeLeave())) return;
  let force = $("forceRescan").checked;
  const redo = mode === "full" || mode === "ocr";
  // 「重跑文字识别」本身就不重建气泡框（只按现有框重跑 OCR），所以不再弹
  // 「要不要重新检测」的二选一——那个弹窗的主按钮是破坏性的，反而容易点错。
  // 想连气泡一起重来，勾顶栏的「强制重扫」，那里有自己的警告。
  if (force && redo) {
    const ok = await uiConfirm({
      title: "强制重扫确认",
      message: "勾选「强制重扫」会重新检测每一页的文字区域，并清空已有译文与手工微调。确定继续吗？",
      confirmText: "强制重扫并运行",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    await api("/api/run", { dir: S.dir, mode: mode || "full", force });
    const keep = S.cur;
    waitJob(() => {
      openDir(S.dir, keep);
      if (mode === "ocr" && !force) {
        toast("已按现有气泡框重跑文字识别（框和位置没动）。要重新检测气泡，在「全部运行 ▾」里勾「强制重扫」再运行。", "info");
      }
    });
  } catch (e) {
    toast(String(e.message), "error");
  }
}

async function runFromPage(pageName, action) {
  if (!S.dir || !pageName) return;
  if (S.jobRunning) {
    toast("已有批量任务在运行中，请等待完成或先取消", "error");
    return;
  }
  const idx = S.pages.findIndex((p) => p.name === pageName);
  if (idx < 0) return;

  const pages = S.pages.slice(idx).map((p) => p.name);
  const rangeDesc = `第 ${idx + 1} 页（${pageName}）到最后一页，共 ${pages.length} 页`;
  const skippedHint = idx > 0 ? `前面 ${idx} 页保持不变。` : "";

  if (!(await commitBeforeLeave())) return;

  let mode = "ocr";
  let force = false;

  if (action === "detect") {
    force = true;
    const ok = await uiConfirm({
      title: "从本页开始识别？",
      message: `将对 ${rangeDesc} 重新检测气泡框并识别文字，这会清空这些页已有的译文与手工微调。${skippedHint}确定继续吗？`,
      confirmText: "开始识别",
      danger: true,
    });
    if (!ok) return;
  } else if (action === "ocr") {
    force = false;
  } else if (action === "translate") {
    mode = "translate";
    force = false;
    let model = "";
    try {
      const c = S.cfg || (S.cfg = await api("/api/config"));
      model = (c && c.api && c.api.model) || "";
    } catch (e) {
      /* 取不到就退回通用说法 */
    }
    const ok = await uiConfirm({
      title: "从本页开始翻译？",
      message: `将按现有原文对 ${rangeDesc} 批量翻译，调用 ${model || "当前配置的翻译接口"}（可能产生费用）。${skippedHint}确定继续吗？`,
      confirmText: "开始翻译",
    });
    if (!ok) return;
  } else if (action === "render") {
    mode = "render";
    force = false;
  } else {
    return;
  }

  try {
    await api("/api/run", { dir: S.dir, pages, mode, force });
    const keep = S.cur;
    waitJob(() => {
      openDir(S.dir, keep);
      if (action === "ocr") {
        toast(`已从第 ${idx + 1} 页起重跑文字识别（共 ${pages.length} 页，原有气泡框和位置没动）`, "info");
      } else if (action === "render") {
        toast(`已从第 ${idx + 1} 页起重新渲染（共 ${pages.length} 页）`, "done");
      }
    });
  } catch (e) {
    toast(String(e.message), "error");
  }
}

async function applyDirectionAll(dir) {
  if (!S.doc) return;
  let n = 0;
  S.doc.boxes.forEach((b) => {
    if (b.kind === "sfx") return;
    b.style = b.style || {};
    if (b.style.direction !== dir) {
      b.style.direction = dir;
      n += 1;
    }
  });
  drawOverlay();
  if (!n) {
    toast("本页已经是这个排版方向了");
    return;
  }
  if (!(await saveDoc())) return;
  const hasText = S.doc.boxes.some((x) => x.enabled && (x.tgt_text || "").trim());
  if (hasText) {
    await quickRender();
  }
  toast(`已将本页 ${n} 个框改为${dir === "v" ? "竖排" : "横排"}`, "done");
}

let pollTimer = null;
function renderJobModal(j) {
  if (!j) return;
  const cancelBtn = $("btnCancelJob");
  if (cancelBtn) cancelBtn.hidden = !j.running;
  $("logSummary").textContent = `${j.stage || "空闲"} · ${j.done || 0}/${j.total || 0} · ${j.message || ""}`;
  const warnEl = $("logWarnings");
  const warns = [];
  if (j.error) warns.push(j.error);
  if (Array.isArray(j.warnings)) warns.push(...j.warnings);
  if (warns.length) {
    warnEl.hidden = false;
    warnEl.textContent = warns.join("\n");
  } else {
    warnEl.hidden = true;
    warnEl.textContent = "";
  }
  $("logPre").textContent = (j.log && j.log.length) ? j.log.join("\n") : "暂无日志";
  $("logPre").scrollTop = $("logPre").scrollHeight;
}

function setEditorLocked(locked) {
  S.jobRunning = !!locked;
  const ed = $("editor");
  if (ed) {
    ed.classList.toggle("busy", !!locked);
    ed.title = locked ? "批量任务运行中，编辑区已锁定（任务线程正在写同一份页面数据）" : "";
  }
  const btn = $("btnCancelJob");
  if (btn) btn.hidden = !locked;
}

function waitJob(onDone) {
  clearInterval(pollTimer);
  setJobPill("准备中…", "running", 6);
  setEditorLocked(true);
  pollTimer = setInterval(async () => {
    let j;
    try {
      j = await api("/api/job");
    } catch (e) {
      return;
    }
    S.lastJob = j;
    if (!$("logModal").hidden) renderJobModal(j);

    const pct = j.total ? Math.round((j.done / j.total) * 100) : 8;
    const text = `${j.stage || ""} ${j.total ? j.done + "/" + j.total : ""} ${j.message || ""}`.trim();
    if (j.running) {
      setJobPill(text, "running", pct);
      return;
    }
    clearInterval(pollTimer);
    setEditorLocked(false);
    if (j.cancelled) {
      setJobPill("已取消", "");
      toast("任务已取消，已完成的页保留在输出目录", "");
    } else if (j.error) {
      setJobPill("失败：" + j.error, "error");
      toast("任务失败：" + j.error, "error");
    } else if (j.warnings && j.warnings.length) {
      setJobPill("完成（有警告）", "error");
      toast("完成，但有警告：" + j.warnings[j.warnings.length - 1], "error");
    } else {
      setJobPill("完成", "done");
      toast("任务执行完成", "done");
    }
    if (onDone) onDone();
  }, 700);
}

/* ------------------------------------------------------------------ 补框与画布平移 */

let addBoxAbort = null;
let addBoxKey = null;

function polyArea(pts) {
  let s = 0;
  for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
    s += pts[j][0] * pts[i][1] - pts[i][0] * pts[j][1];
  }
  return Math.abs(s / 2);
}

function setupAddBox() {
  const svg = $("overlay");
  const canvas = $("canvas");
  const ns = "http://www.w3.org/2000/svg";
  let start = null;      // 矩形起点
  let ghost = null;      // 矩形预览
  let penPts = [];       // 钢笔已确定的顶点（文档坐标）
  let penLine = null;    // 钢笔已确定的折线
  let penRubber = null;  // 最后一点 → 鼠标
  let penClose = null;   // 鼠标 → 第一点（提示闭合后的形状）
  let penDots = null;    // 顶点手柄
  let dimText = null;    // 跟着鼠标的尺寸

  // 屏幕 1px 等于多少文档像素：手柄粗细、命中半径都按屏幕尺寸换算，缩放后手感不变
  function pxScale() {
    const r = canvas.getBoundingClientRect();
    return r.width > 0 && S.doc ? S.doc.width / r.width : 1;
  }

  function toDoc(e) {
    const r = canvas.getBoundingClientRect();
    return [
      Math.max(0, Math.min(S.doc.width, Math.round(((e.clientX - r.left) / r.width) * S.doc.width))),
      Math.max(0, Math.min(S.doc.height, Math.round(((e.clientY - r.top) / r.height) * S.doc.height))),
    ];
  }

  function dim(text, x, y) {
    if (!dimText) return;
    dimText.setAttribute("x", x + 4);
    dimText.setAttribute("y", Math.max(16, y - 6));
    dimText.textContent = text;
  }

  function clearPen() {
    penPts = [];
    [penLine, penRubber, penClose, penDots].forEach((el) => { if (el) el.remove(); });
    penLine = penRubber = penClose = penDots = null;
  }

  // 重画钢笔折线、顶点手柄和到鼠标的橡皮筋；hover 为空表示鼠标不在画布上
  function drawPen(hover) {
    if (!penPts.length) { clearPen(); return; }
    // overlay 被 drawOverlay 重绘过（按 H、自动渲染等）会把预览节点摘掉，重建一套
    if (penLine && !penLine.isConnected) {
      penLine = penRubber = penClose = penDots = null;
    }
    if (!penLine) {
      penLine = document.createElementNS(ns, "polyline");
      penLine.setAttribute("class", "ghost pen");
      svg.appendChild(penLine);
      penDots = document.createElementNS(ns, "g");
      svg.appendChild(penDots);
      penClose = document.createElementNS(ns, "line");
      penClose.setAttribute("class", "pen-rubber pen-close");
      svg.appendChild(penClose);
      penRubber = document.createElementNS(ns, "line");
      penRubber.setAttribute("class", "pen-rubber");
      svg.appendChild(penRubber);
    }
    const s = pxScale();
    const first = penPts[0];
    const atFirst = hover && penPts.length >= 3 &&
      Math.hypot(hover[0] - first[0], hover[1] - first[1]) <= 9 * s;

    penLine.setAttribute("points", penPts.map((p) => p.join(",")).join(" "));

    penDots.textContent = "";
    penPts.forEach(([x, y], i) => {
      const c = document.createElementNS(ns, "circle");
      c.setAttribute("cx", x);
      c.setAttribute("cy", y);
      c.setAttribute("r", (i === 0 ? 4.4 : 3.4) * s);
      c.setAttribute("class", "pen-dot" + (i === 0 ? " first" : "") + (i === 0 && atFirst ? " hot" : ""));
      penDots.appendChild(c);
    });

    const last = penPts[penPts.length - 1];
    const show = !!hover;
    if (show) {
      penRubber.setAttribute("x1", last[0]);
      penRubber.setAttribute("y1", last[1]);
      penRubber.setAttribute("x2", hover[0]);
      penRubber.setAttribute("y2", hover[1]);
      penClose.setAttribute("x1", hover[0]);
      penClose.setAttribute("y1", hover[1]);
      penClose.setAttribute("x2", first[0]);
      penClose.setAttribute("y2", first[1]);
    }
    penRubber.setAttribute("visibility", show ? "visible" : "hidden");
    penClose.setAttribute("visibility", show && penPts.length >= 2 ? "visible" : "hidden");
    penLine.setAttribute("class", "ghost pen" + (atFirst ? " closing" : ""));
  }

  function finishPen() {
    if (penPts.length < 3) {
      toast("钢笔至少要点 3 个点才能围出区域", "error");
      return false;
    }
    if (polyArea(penPts) < 64) {
      toast("围出的区域太小了：再描几点，或按 Backspace 撤掉重点的", "error");
      return false;
    }
    const pts = penPts.slice();
    clearPen();
    submit({ points: pts, pen: true });
    return true;
  }

  function abort() {
    start = null;
    clearPen();
    if (ghost) { ghost.remove(); ghost = null; }
    if (dimText) { dimText.remove(); dimText = null; }
  }
  addBoxAbort = abort;

  // 钢笔的键盘操作：返回 true 表示这次按键已被消费
  addBoxKey = (e) => {
    if (!S.addMode || S.addShape !== "pen") return false;
    if (e.key === "Backspace" || e.key === "Delete") {
      if (!penPts.length) return false;
      penPts.pop();
      drawPen();
      return true;
    }
    if (e.key === "Enter") {
      if (!penPts.length) return false;
      finishPen();
      return true;
    }
    if (e.key === "Escape") {
      if (!penPts.length) return false;   // 交给全局：退出补框
      clearPen();
      return true;
    }
    return false;
  };

  async function submit(payload) {
    try {
      // 补框接口是「从磁盘读页面 → 追加一个框 → 写回」的，返回的是磁盘那份 doc。
      // 如果刚点过「启用/跳过」但自动保存还没跑（700ms 防抖），磁盘上仍是旧状态，
      // 服务端返回的 doc 会把刚才的开关整个盖回去——表现就是「补完框，之前的开关全白点了」。
      // 所以先把当前改动落盘，再补框。
      if (!(await saveDoc())) {
        toast("当前改动没保存成功，先别补框（详情见上一条提示）", "error");
        return;
      }
      const r = await api("/api/page/addbox", Object.assign({ dir: S.dir, name: S.cur }, payload));
      S.doc = r.doc;
      if (r.areas) S.areas = r.areas;
      syncCurrentPageMeta();
      renderPageList();
      setAddMode(false);
      selectBox(r.box.id);
      toast(`已补框 #${r.box.id}`, "done");
    } catch (err) {
      toast(String(err.message), "error");
    }
  }

  canvas.addEventListener("mousedown", (e) => {
    if (e.button !== 0 || !S.addMode || !S.doc) return;
    const [x, y] = toDoc(e);

    if (S.addShape === "pen") {
      e.preventDefault();
      // 点回起点就算闭合；半径按屏幕 9px 换算，放大缩小都好点中
      if (penPts.length >= 3 &&
          Math.hypot(x - penPts[0][0], y - penPts[0][1]) <= 9 * pxScale()) {
        finishPen();
        return;
      }
      penPts.push([x, y]);
      drawPen([x, y]);
      return;
    }

    dimText = document.createElementNS(ns, "text");
    dimText.setAttribute("class", "lbl");
    dimText.style.fontSize = Math.max(12, Math.round(S.doc.width / 68)) + "px";
    svg.appendChild(dimText);

    start = [x, y];
    ghost = document.createElementNS(ns, "rect");
    ghost.setAttribute("class", "ghost");
    ghost.setAttribute("x", x);
    ghost.setAttribute("y", y);
    ghost.setAttribute("width", 0);
    ghost.setAttribute("height", 0);
    svg.appendChild(ghost);
    e.preventDefault();
  });

  window.addEventListener("mousemove", (e) => {
    if (S.addMode && S.addShape === "pen" && penPts.length) {
      const [x, y] = toDoc(e);
      drawPen([x, y]);
      return;
    }
    if (!start || !ghost) return;
    const [x, y] = toDoc(e);
    const x0 = Math.min(x, start[0]);
    const y0 = Math.min(y, start[1]);
    const w = Math.abs(x - start[0]);
    const h = Math.abs(y - start[1]);
    ghost.setAttribute("x", x0);
    ghost.setAttribute("y", y0);
    ghost.setAttribute("width", w);
    ghost.setAttribute("height", h);
    dim(`${w} × ${h}`, x0, y0);
  });

  // 双击结束钢笔：双击前的两次 mousedown 各加了一个点，末尾那个与上一个几乎重合，先去掉
  canvas.addEventListener("dblclick", (e) => {
    if (!S.addMode || S.addShape !== "pen" || !penPts.length) return;
    e.preventDefault();
    if (penPts.length >= 2) {
      const a = penPts[penPts.length - 1];
      const b = penPts[penPts.length - 2];
      if (Math.hypot(a[0] - b[0], a[1] - b[1]) <= 4 * pxScale()) penPts.pop();
    }
    finishPen();
  });

  window.addEventListener("mouseup", async (e) => {
    if (!start || !ghost) return;
    const [x, y] = toDoc(e);
    const x0 = Math.min(x, start[0]);
    const y0 = Math.min(y, start[1]);
    const w = Math.abs(x - start[0]);
    const h = Math.abs(y - start[1]);
    ghost.remove();
    if (dimText) dimText.remove();
    ghost = null;
    dimText = null;
    const wasAdd = S.addMode;
    start = null;
    if (w < 8 || h < 8 || !wasAdd) return;
    await submit({ x: x0, y: y0, w, h });
  });
}

function setAddMode(on, shape) {
  if (shape) setAddShape(shape);
  S.addMode = !!on && !!S.doc;
  if (!S.addMode && addBoxAbort) addBoxAbort();
  $("btnAddBox").classList.toggle("primary", S.addMode);
  $("addBoxBanner").hidden = !S.addMode;
  $("canvas").style.cursor = S.addMode ? "crosshair" : "";
  // 补框时覆盖层不接点击：点到已有框会误选中，还会触发 drawOverlay 把钢笔预览清掉
  $("canvas").classList.toggle("adding", S.addMode);
  $("overlay").classList.toggle("overlay-hidden", !S.showOverlay && !S.addMode);
  drawOverlay();
}

function setAddShape(shape) {
  S.addShape = shape === "pen" ? "pen" : "rect";
  // 换形状时把没画完的路径清掉，免得钢笔点留在矩形模式里
  if (addBoxAbort) addBoxAbort();
  try { localStorage.setItem("mt.addShape", S.addShape); } catch (e) { /* 隐私模式写不进去就算了 */ }
  document.querySelectorAll("#addShapeSeg .segbtn").forEach((b) => {
    b.classList.toggle("active", b.dataset.shape === S.addShape);
  });
  // 工具栏里放不下长句提示，完整说法在按钮 title 和进入模式时的 toast 里
}

function setupViewportInteractions() {
  const wrap = $("canvasWrap");
  let panState = null;

  wrap.addEventListener("wheel", (e) => {
    if (!S.doc || !(e.ctrlKey || e.metaKey)) return;
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.12 : 1 / 1.12;
    setZoom(S.zoom * factor, e);
  }, { passive: false });

  // 中键拖拽平移；左键在画布空白处拖出选框（批量选中文本框）
  wrap.addEventListener("mousedown", (e) => {
    if (!S.doc) return;
    const onCanvasBg = e.target === wrap;
    if (e.button === 1 || (e.button === 0 && onCanvasBg)) {
      e.preventDefault();
      panState = {
        x: e.clientX,
        y: e.clientY,
        sl: wrap.scrollLeft,
        st: wrap.scrollTop,
      };
      wrap.classList.add("panning", "active-pan");
    }
  });

  window.addEventListener("mousemove", (e) => {
    if (!panState) return;
    wrap.scrollLeft = panState.sl - (e.clientX - panState.x);
    wrap.scrollTop = panState.st - (e.clientY - panState.y);
  });

  window.addEventListener("mouseup", () => {
    if (!panState) return;
    panState = null;
    wrap.classList.remove("panning", "active-pan");
  });

  // 点画布外空白区取消选中框，回到本页概览列表
  wrap.addEventListener("click", (e) => {
    if (e.target === wrap && S.sel != null && !S.addMode) {
      selectBox(null);
    }
  });

  // ---- 左键框选：在画布上拖出矩形，松手后选中与矩形相交的所有文本框 ----
  let marquee = null;

  wrap.addEventListener("mousedown", (e) => {
    if (!S.doc || e.button !== 0 || S.addMode) return;
    const canvas = $("canvas");
    const onCanvas = e.target === $("overlay") || e.target === $("pageImg") || e.target === canvas;
    if (!onCanvas) return;   // 点在框上（.hit）交给已有的点选逻辑
    e.preventDefault();
    const start = docPoint(e);
    const additive = e.ctrlKey || e.metaKey || e.shiftKey;
    const base = additive ? new Set(S.selSet) : new Set();
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    rect.setAttribute("class", "marquee");
    rect.setAttribute("x", start[0]);
    rect.setAttribute("y", start[1]);
    rect.setAttribute("width", 0);
    rect.setAttribute("height", 0);
    $("overlay").appendChild(rect);
    marquee = { start, rect, base, additive, moved: false };

    const onMove = (ev) => {
      if (!marquee) return;
      const p = docPoint(ev);
      const x = Math.min(start[0], p[0]);
      const y = Math.min(start[1], p[1]);
      const w = Math.abs(p[0] - start[0]);
      const h = Math.abs(p[1] - start[1]);
      if (w > 2 || h > 2) marquee.moved = true;
      rect.setAttribute("x", x);
      rect.setAttribute("y", y);
      rect.setAttribute("width", w);
      rect.setAttribute("height", h);
    };

    const finish = (ev, cancelled) => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onCancel);
      const m = marquee;
      marquee = null;
      if (!m) return;
      m.rect.remove();
      if (cancelled || !m.moved) {
        // 没拖动 = 普通点空白：清空选择（加了修饰键就别清，避免误抹已选的）
        if (!cancelled && !m.additive) selectBox(null);
        return;
      }
      const p = docPoint(ev);
      const x1 = Math.min(m.start[0], p[0]);
      const y1 = Math.min(m.start[1], p[1]);
      const x2 = Math.max(m.start[0], p[0]);
      const y2 = Math.max(m.start[1], p[1]);
      const hit = S.doc.boxes
        .filter((b) => {
          const bb = boxBBox(b);
          return bb[0] <= x2 && bb[2] >= x1 && bb[1] <= y2 && bb[3] >= y1;
        })
        .map((b) => b.id);
      const ids = m.additive ? Array.from(new Set([...m.base, ...hit])) : hit;
      setSelection(ids);
      if (ids.length > 1) toast(`已框选 ${ids.length} 个文本框，按 D 删除`);
      else if (ids.length === 1) toast("已选中 1 个文本框（按住左键拖可多选）");
    };

    const onUp = (ev) => finish(ev, false);
    const onCancel = (ev) => finish(ev, true);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onCancel);
  });

  if (typeof ResizeObserver !== "undefined") {
    new ResizeObserver(() => {
      if (S.doc && S.zoomMode === "fit") applyCanvasZoom();
    }).observe(wrap);
  }
}

/* ------------------------------------------------------------------ 批量操作 */

// 删除所有选中的框。单框删除是它的特例（选中集合里只有一个）。
async function deleteSelectedBoxes() {
  if (!S.doc || !S.selSet.size) return;
  const ids = Array.from(S.selSet);
  const ok = await uiConfirm({
    title: ids.length > 1 ? `删除 ${ids.length} 个文本框` : "删除文本框",
    message: ids.length > 1
      ? `确定删除这 ${ids.length} 个文本框吗（#${ids.join(" #")}）？删除后可通过「重新检测」恢复。`
      : `确定删除 #${ids[0]} 文本框吗？删除后可通过「重新检测」恢复。`,
    confirmText: "确认删除",
    danger: true,
  });
  if (!ok) return;
  S.doc.boxes = S.doc.boxes.filter((b) => !S.selSet.has(b.id));
  S.selSet.clear();
  S.sel = null;
  // 只存 JSON 不够：磁盘上那张成图里，「已经删掉的字」还在，
  // 批量导出会拿到过期图片。走一次渲染让图跟上数据。
  await renderCurrent({ silent: true });
  drawOverlay();
  showInspector();
  toast(ids.length > 1 ? `已删除 ${ids.length} 个文本框，成图已更新` : "已删除文本框，成图已更新", "done");
}

async function setSelectedEnabled(on) {
  const picked = selectedBoxes();
  if (!picked.length) return;
  picked.forEach((b) => { b.enabled = on; });
  // 检查器里那个开关是「锚点框」的镜像：批量改完不同步它，
  // saveDoc() 里的 applyEditor() 会拿旧值把锚点框改回去（看起来「批量开关只生效了别的框」）。
  const anchor = S.doc.boxes.find((b) => b.id === S.sel);
  if (anchor && $("fEnabled")) $("fEnabled").checked = !!anchor.enabled;
  drawOverlay();
  if (!(await saveDoc())) return;
  renderOverview();
  scheduleAutoRender(300);
  toast(`已${on ? "启用" : "跳过"} ${picked.length} 个文本框`, "done");
}

/* ------------------------------------------------------------------ 设置 */

function switchSettingsTab(tabName) {
  $("settingsTabs").querySelectorAll(".tab-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll("#settingsModal .tab-pane").forEach((p) => {
    const active = p.dataset.pane === tabName;
    p.classList.toggle("active", active);
    p.hidden = !active;
  });
}

async function openSettings() {
  openModal($("settingsModal"));
  switchSettingsTab("api");
  try {
    const [c, fRes] = await Promise.all([api("/api/config"), api("/api/fonts")]);
    S.cfg = c;
    const gFont = $("cFontGlobal");
    gFont.innerHTML = '<option value="">自动挑选系统字体</option>';
    (fRes.fonts || []).forEach((f) => {
      const o = document.createElement("option");
      o.value = f.name;
      o.textContent = f.name;
      gFont.appendChild(o);
    });

    $("cBaseUrl").value = c.api.base_url || "";
    $("cApiKey").value = c.api.api_key || "";
    $("cApiKey").type = "password";
    $("btnToggleKey").textContent = "显示";
    $("cModel").value = c.api.model || "";
    $("cTemp").value = c.api.temperature ?? 0.35;
    $("cChunk").value = c.api.chunk_size ?? 30;
    $("cTimeout").value = c.api.timeout ?? 120;

    $("cLang").value = c.source_lang || "auto";
    $("cDir").value = c.render.direction || "h";
    $("cBgMode").value = c.render.bg_mode || "auto";
    $("cFontGlobal").value = c.render.font || "";
    $("cMinSize").value = c.render.min_font_size ?? 10;
    $("cMaxSize").value = c.render.max_font_size ?? 46;

    $("dCirc").value = c.detect.min_circularity ?? 0.6;
    $("dMaxArea").value = c.detect.max_area_ratio ?? 0.2;
    $("dCharlike").value = c.detect.min_charlike ?? 2;
    $("dLineInk").value = c.detect.max_line_ink ?? 0.35;
    $("dStroke").value = c.detect.min_stroke_area ?? 15;
    $("dGap").value = c.detect.close_gap ?? 2;
    $("dLuma").value = c.detect.min_luma ?? 165;
    $("dFill").value = c.detect.min_fill ?? 0.5;
    $("dFreeText").checked = c.detect.free_text !== false;
    syncAllDetectSliders();
    syncDetectPreset();

    $("cfgStatus").textContent = c.api.api_key_masked ? "当前 Key：" + c.api.api_key_masked : "尚未配置 Key";
  } catch (e) {
    toast(String(e.message), "error");
  }
}

/* 检测灵敏度三档。数字是实测出来的，不是拍的：
   6 类「该检出」样例上，标准档召回 3/6、宽松档 5/6（多捞回灰底气泡和大旁白框）；
   3 张干扰图（网点、纯线稿、不规则白区）上三档误检都是 0。

   注意 close_gap 只做「描边断口修复」，不跟着灵敏度走：三档都用 ≤2。
   早期把宽松档设成 4，实测适得其反——膨胀 9px 会把贴边的字和描边粘成一片，
   白区被切出深凹槽、圆度从 0.8 掉到 0.08，塞满字的密排气泡整块被判死
   （990×1440 的本子第 15 页：宽松档漏掉两个满是字的气泡，标准档反而能检出）。
   整本 16 页统计也印证：gap=4 共 167 框 < gap=3 的 178 < gap=2 的 174，
   峰值在 3 但 4 明显掉档。要修断口请在面板上手动调这一格，别塞进预设。 */
const DETECT_PRESETS = {
  strict: { min_luma: 175, max_area_ratio: 0.15, min_stroke_area: 18, close_gap: 1,
            min_circularity: 0.70, min_charlike: 3, max_line_ink: 0.30, min_fill: 0.55 },
  normal: { min_luma: 165, max_area_ratio: 0.20, min_stroke_area: 15, close_gap: 2,
            min_circularity: 0.60, min_charlike: 2, max_line_ink: 0.35, min_fill: 0.50 },
  loose: { min_luma: 130, max_area_ratio: 0.40, min_stroke_area: 9, close_gap: 2,
           min_circularity: 0.42, min_charlike: 1, max_line_ink: 0.55, min_fill: 0.38 },
};

const DETECT_FIELDS = {
  min_luma: "dLuma", max_area_ratio: "dMaxArea", min_stroke_area: "dStroke",
  close_gap: "dGap", min_circularity: "dCirc", min_charlike: "dCharlike",
  max_line_ink: "dLineInk", min_fill: "dFill",
};

function detectSlider(id) {
  return document.querySelector('.det-slider[data-for="' + id + '"]');
}

/* 把当前值换算成已填充百分比写进 --p，轨道渐变靠它上色 */
function paintDetectSlider(id) {
  const r = detectSlider(id);
  if (!r || r.value === "") return;
  const lo = parseFloat(r.min);
  const hi = parseFloat(r.max);
  const v = parseFloat(r.value);
  const p = hi > lo ? ((v - lo) / (hi - lo)) * 100 : 0;
  r.style.setProperty("--p", Math.max(0, Math.min(100, p)).toFixed(2) + "%");
}

function markDetectPreset(name) {
  const on = name || "custom";
  document.querySelectorAll(".preset-chip[data-dpreset]").forEach((b) => {
    b.classList.toggle("on", b.dataset.dpreset === on);
  });
}

/* 缺口闭运算 ≥3 时警告：膨胀半径跟着 gap 走，会把贴边的字和描边粘住，
   密排气泡反而漏检（详见 DETECT_PRESETS 注释） */
function updateGapWarn() {
  const el = $("dGapWarn");
  if (el) el.hidden = !(parseFloat($("dGap").value) >= 3);
}

function applyDetectPreset(name) {
  const p = DETECT_PRESETS[name];
  if (!p) return;
  for (const [k, id] of Object.entries(DETECT_FIELDS)) $(id).value = p[k];
  syncAllDetectSliders();
  updateGapWarn();
  markDetectPreset(name);
}

/* 读数前先把 8 个滑块推到数字所在位置（配完置 / 打开面板时用） */
function syncAllDetectSliders() {
  for (const id of Object.values(DETECT_FIELDS)) {
    const r = detectSlider(id);
    if (!r || $(id).value === "") continue;
    r.value = $(id).value;
    paintDetectSlider(id);
  }
}

/* 手改任一数字或拖任一滑块后，等于某档就点亮那档，否则亮「自定义」 */
function syncDetectPreset() {
  updateGapWarn();
  const cur = {};
  for (const [k, id] of Object.entries(DETECT_FIELDS)) cur[k] = parseFloat($(id).value);
  for (const [name, p] of Object.entries(DETECT_PRESETS)) {
    if (Object.keys(p).every((k) => Math.abs(cur[k] - p[k]) < 1e-9)) {
      markDetectPreset(name);
      return;
    }
  }
  markDetectPreset("custom");
}

/* ---------------------------------------------------------------- 整话术语表 */

function glIsStale(g) {
  const n = (g && g.terms ? g.terms.length : 0);
  if (!n) return false;
  const cur = (g.current || {}).count || 0;
  return cur !== ((g.based_on || {}).count || 0);
}

function glStatusText(g) {
  const n = (g.terms || []).length;
  const cur = (g.current || {}).count || 0;
  const base = (g.based_on || {}).count || 0;
  const when = g.extracted_at
    ? new Date(g.extracted_at * 1000).toLocaleString("zh-CN", { hour12: false })
    : "";
  if (!n) {
    return cur
      ? `这本书还没有术语表。当前全书 ${cur} 条对白，点右上「提取」让模型挑出人名、称谓与专有名词。`
      : "这本书还没有术语表，也还没有识别出原文。先跑一次识别。";
  }
  const tail = g.model ? `，${g.model}` : "";
  if (cur !== base) {
    return `表里 ${n} 条，基于 ${base} 条对白提取（${when}${tail}）。当前全书 ${cur} 条——数目对不上，说明提取之后又识别过新页，可能缺词，建议重新提取。`;
  }
  return `表里 ${n} 条，基于 ${base} 条对白提取（${when}${tail}）。与当前全书一致。`;
}

/** 刷新顶栏徽标：87 = 已提条数，87/94 = 与当前对白数不一致，— = 还没提取 */
async function refreshGlossary() {
  const btn = $("btnGlossary");
  const badge = $("glBadge");
  if (!btn || !badge) return null;
  const paint = (n, cur, base) => {
    const stale = n > 0 && cur !== base;
    btn.classList.toggle("has-gl", n > 0);
    btn.classList.toggle("is-stale", stale);
    // 只显示条数。曾经想写成「87/94」（术语条数 / 全书对白条数），但两者量纲不同：
    // 4 条术语对 4 条对白会渲染成「4/4」，看着像「一切正常」，实际是告警态。
    // 过期与否交给颜色 + 悬停说明 + 面板里的整句解释，不在一枚小徽标里塞除法。
    badge.textContent = n === 0 ? "—" : String(n);
    btn.title = n === 0
      ? "整话术语表：还没提取。点开可让模型挑出人名与专有名词"
      : `整话术语表：${n} 条${stale ? `。提取之后全书对白变成了 ${cur} 条，可能缺词，建议重新提取` : "，与当前全书一致"}`;
  };
  if (!S.dir) {
    S.glossary = null;
    paint(0, 0, 0);
    return null;
  }
  try {
    const g = await api("/api/glossary?dir=" + encodeURIComponent(S.dir));
    S.glossary = g;
    paint((g.terms || []).length, (g.current || {}).count || 0, (g.based_on || {}).count || 0);
    return g;
  } catch (e) {
    S.glossary = null;
    paint(0, 0, 0);
    return null;
  }
}

function glRow(term) {
  const row = document.createElement("div");
  row.className = "gl-row";

  const src = document.createElement("input");
  src.type = "text";
  src.className = "gl-src";
  src.value = term.src || "";
  src.placeholder = "原文";

  const arrow = document.createElement("span");
  arrow.className = "gl-arrow";
  arrow.textContent = "→";

  const zh = document.createElement("input");
  zh.type = "text";
  zh.className = "gl-zh" + (term.manual ? " gl-manual" : "");
  zh.value = term.zh || "";
  zh.placeholder = "译法";
  if (term.manual) zh.title = "手改过的译法，重新提取时会保留";

  const mark = () => {
    zh.classList.add("gl-manual");
    zh.title = "手改过的译法，重新提取时会保留";
  };
  src.addEventListener("input", mark);
  zh.addEventListener("input", mark);

  const del = document.createElement("button");
  del.type = "button";
  del.className = "gl-del";
  del.textContent = "×";
  del.title = "删掉这一条";
  del.onclick = () => row.remove();

  row.append(src, arrow, zh, del);
  return row;
}

function renderGlossaryList() {
  const box = $("glList");
  if (!box) return;
  const terms = (S.glossary && S.glossary.terms) || [];
  box.innerHTML = "";
  if (!terms.length) {
    box.innerHTML = '<div class="gl-empty">提取之后，人名、称谓、专有名词会列在这里，可以逐条改。</div>';
    return;
  }
  terms.forEach((t) => box.appendChild(glRow(t)));
}

function readGlossaryRows() {
  const out = [];
  $("glList").querySelectorAll(".gl-row").forEach((row) => {
    const src = row.querySelector(".gl-src").value.trim();
    const zhEl = row.querySelector(".gl-zh");
    const zh = zhEl.value.trim();
    if (!src || !zh) return;   // 空行直接丢掉，不报错
    out.push({ src, zh, manual: zhEl.classList.contains("gl-manual") });
  });
  return out;
}

function paintGlossary(g) {
  S.glossary = g;
  $("glStatus").textContent = glStatusText(g);
  $("glStatus").classList.toggle("stale", glIsStale(g));
  $("glUse").checked = !!g.use_glossary;
  renderGlossaryList();
}

async function openGlossary() {
  if (!S.dir) {
    toast("先打开一个书籍目录", "error");
    return;
  }
  openModal($("glossaryModal"));
  $("glStatus").textContent = "读取中…";
  $("glStatus").classList.remove("stale");
  $("glList").innerHTML = '<div class="gl-empty">读取中…</div>';
  const g = await refreshGlossary();
  if (!g) {
    $("glStatus").textContent = "读取术语表失败";
    $("glStatus").classList.add("stale");
    return;
  }
  paintGlossary(g);
}

async function saveGlossary() {
  if (!S.dir) return;
  const terms = readGlossaryRows();
  try {
    const g = await api("/api/glossary", { dir: S.dir, terms }, "PUT");
    paintGlossary(g);
    await refreshGlossary();
    toast(`已保存 ${terms.length} 条术语`, "done");
  } catch (e) {
    toast(String(e.message), "error");
  }
}

async function buildGlossary() {
  if (!S.dir) {
    toast("先打开一个书籍目录", "error");
    return;
  }
  const btn = $("glBuild");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "提取中…";
  $("glStatus").textContent = "正在调用模型提取术语，可能要十几秒…";
  $("glStatus").classList.remove("stale");
  try {
    const g = await api("/api/glossary/build", { dir: S.dir });
    paintGlossary(g);
    await refreshGlossary();
    const warn = (g.warnings || [])[0];
    if (warn) {
      // 状态条用 pre-line，另起一行放警告，别跟正文挤成「。；保留 1 条」
      $("glStatus").textContent = glStatusText(g) + "\n" + warn;
      $("glStatus").classList.add("stale");
    }
    if ((g.terms || []).length) toast(`提取到 ${g.terms.length} 条术语`, "done");
    else toast(warn || "模型没有给出术语", "error");
  } catch (e) {
    const msg = String(e.message);
    $("glStatus").textContent = msg;
    $("glStatus").classList.add("stale");
    toast(msg, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

async function saveGlossarySwitch() {
  try {
    const c = S.cfg || (await api("/api/config"));
    delete c.api.api_key_masked;
    c.api.use_glossary = $("glUse").checked;
    S.cfg = await api("/api/config", { config: c });
    toast($("glUse").checked ? "已开启：没有术语表时自动提取" : "已关闭自动提取", "done");
  } catch (e) {
    $("glUse").checked = !$("glUse").checked;   // 存不上就翻回去，别让界面撒谎
    toast(String(e.message), "error");
  }
}

async function saveSettings() {
  try {
    const c = S.cfg || (await api("/api/config"));
    delete c.api.api_key_masked;
    c.api.base_url = $("cBaseUrl").value.trim();
    c.api.api_key = $("cApiKey").value.trim();
    c.api.model = $("cModel").value.trim();
    c.api.temperature = parseFloat($("cTemp").value || "0.35");
    c.api.chunk_size = parseInt($("cChunk").value || "30", 10);
    c.api.timeout = parseInt($("cTimeout").value || "120", 10);
    // use_glossary 不在这里改：它已经搬到顶栏「术语表」面板里，
    // 留在这里会出现「设置里改了、面板没变」的双份真相。

    c.source_lang = $("cLang").value;
    c.render.direction = $("cDir").value;
    c.render.bg_mode = $("cBgMode").value;
    c.render.font = $("cFontGlobal").value;
    c.render.min_font_size = parseInt($("cMinSize").value || "10", 10);
    c.render.max_font_size = parseInt($("cMaxSize").value || "46", 10);

    c.detect.min_circularity = parseFloat($("dCirc").value || "0.6");
    c.detect.max_area_ratio = parseFloat($("dMaxArea").value || "0.2");
    c.detect.min_charlike = parseInt($("dCharlike").value || "2", 10);
    c.detect.max_line_ink = parseFloat($("dLineInk").value || "0.35");
    c.detect.min_stroke_area = parseInt($("dStroke").value || "15", 10);
    c.detect.close_gap = parseInt($("dGap").value || "2", 10);
    c.detect.min_luma = parseFloat($("dLuma").value || "165");
    c.detect.min_fill = parseFloat($("dFill").value || "0.5");
    c.detect.free_text = $("dFreeText").checked;

    const saved = await api("/api/config", { config: c });
    S.cfg = saved;
    closeModal($("settingsModal"));
    await refreshHealth();
    toast("设置已保存", "done");
  } catch (e) {
    toast(String(e.message), "error");
  }
}

/* ------------------------------------------------------------------ 绑定事件 */

let picking = false;
async function pickFolderNative() {
  if (picking) return;
  picking = true;
  const btn = $("btnBrowse");
  btn.disabled = true;
  toast("正在打开系统文件夹选择框…", "running");
  try {
    const r = await api("/api/pick-folder", { title: "选择漫画图片目录", initial: S.dir || "" });
    if (r.path) {
      await openDir(r.path);
    } else {
      toast("已取消选择");
    }
  } catch (e) {
    toast("系统对话框不可用，改用页内目录浏览", "error");
    await openBrowser();
  } finally {
    picking = false;
    btn.disabled = false;
  }
}

function bind() {
  // 主题切换
  applyTheme(localStorage.getItem("mt.theme") || "dark");
  $("btnTheme").onclick = () => {
    const cur = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(cur === "dark" ? "light" : "dark");
  };

  // 目录操作 & 菜单
  $("btnBrowse").onclick = pickFolderNative;
  $("btnEmptyBrowse").onclick = pickFolderNative;
  $("btnEmptySamples").onclick = () => openDir("samples");
  $("btnOpen").onclick = () => openDir($("dirInput").value.trim());
  $("dirInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") openDir($("dirInput").value.trim());
  });

  $("btnRecent").onclick = (e) => {
    e.stopPropagation();
    const menu = $("recentMenu");
    if (menu.hidden) renderRecentMenu();
    menu.hidden = !menu.hidden;
    $("runMenu").hidden = true;
    const pm = $("pageActionMenu");
    if (pm) pm.hidden = true;
  };

  $("btnRunMenu").onclick = (e) => {
    e.stopPropagation();
    $("runMenu").hidden = !$("runMenu").hidden;
    $("recentMenu").hidden = true;
    const pm = $("pageActionMenu");
    if (pm) pm.hidden = true;
    closePageContextMenu();
  };

  $("runMenu").querySelectorAll("[data-run-mode]").forEach((btn) => {
    btn.onclick = () => {
      $("runMenu").hidden = true;
      runBatch(btn.dataset.runMode);
    };
  });

  const syncForceRescanDot = () => {
    const dot = $("forceRescanDot");
    const chk = $("forceRescan");
    if (dot && chk) dot.hidden = !chk.checked;
  };
  const forceRescanRow = $("forceRescan") && $("forceRescan").closest("label");
  if (forceRescanRow) {
    forceRescanRow.addEventListener("click", (e) => e.stopPropagation());
  }
  if ($("forceRescan")) {
    $("forceRescan").addEventListener("change", syncForceRescanDot);
    syncForceRescanDot();
  }

  const pageMenuBtn = $("btnPageMenu");
  const pageActionMenu = $("pageActionMenu");
  if (pageMenuBtn && pageActionMenu) {
    pageMenuBtn.onclick = (e) => {
      e.stopPropagation();
      pageActionMenu.hidden = !pageActionMenu.hidden;
      $("recentMenu").hidden = true;
      $("runMenu").hidden = true;
      closePageContextMenu();
    };
  }

  const pageCtxMenu = $("pageContextMenu");
  if (pageCtxMenu) {
    pageCtxMenu.querySelectorAll("[data-ctx-action]").forEach((btn) => {
      btn.onclick = () => {
        const target = ctxPageName;
        closePageContextMenu();
        if (target) runFromPage(target, btn.dataset.ctxAction);
      };
    });
  }

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".pathbox")) $("recentMenu").hidden = true;
    if (!e.target.closest(".split-btn")) $("runMenu").hidden = true;
    if (pageActionMenu && !e.target.closest(".popover-wrap")) pageActionMenu.hidden = true;
    if (!e.target.closest("#pageContextMenu")) closePageContextMenu();
  });

  document.addEventListener("contextmenu", (e) => {
    if (!e.target.closest("#pagelist .pageitem")) closePageContextMenu();
  });

  $("pagelist").addEventListener("scroll", closePageContextMenu, { passive: true });
  window.addEventListener("resize", closePageContextMenu);

  $("btnRunAll").onclick = async () => {
    if (!S.dir) {
      toast("请先打开一个漫画图片目录", "error");
      return;
    }
    const n = S.pages ? S.pages.length : 0;
    // 顺手把模型名带上，让人一眼看出这次会调到哪个接口（配置只在点开设置时才加载过，这里补一次）
    let model = "";
    try {
      const c = S.cfg || (S.cfg = await api("/api/config"));
      model = (c && c.api && c.api.model) || "";
    } catch (e) {
      /* 取不到就退回通用说法 */
    }
    const ok = await uiConfirm({
      title: "确认运行所有？",
      message: n
        ? `将对 ${n} 页依次执行「检测 → 识别 → 翻译 → 嵌字」。翻译会调用 ${model || "当前配置的翻译接口"}，可能产生费用；运行期间请勿关闭页签。`
        : "还没有读取到页面，仍要开始运行吗？",
      confirmText: "开始运行",
    });
    if (!ok) return;
    runBatch("full");
  };

  // 术语表：顶栏按钮 → 面板（查看 / 手改 / 重新提取 / 自动提取开关）
  $("btnGlossary").onclick = openGlossary;
  $("glClose").onclick = () => (closeModal($("glossaryModal")));
  $("glossaryModal").onclick = (e) => {
    if (e.target === $("glossaryModal")) closeModal($("glossaryModal"));
  };
  $("glAdd").onclick = () => {
    if ($("glList").querySelector(".gl-empty")) $("glList").innerHTML = "";
    // 手动加的行天生就是「手改」，重新提取时不能被模型覆盖
    const row = glRow({ src: "", zh: "", manual: true });
    $("glList").appendChild(row);
    row.querySelector(".gl-src").focus();
  };
  $("glSave").onclick = saveGlossary;
  $("glBuild").onclick = buildGlossary;
  $("glUse").onchange = saveGlossarySwitch;

  // 日志 & 快捷键 & 设置弹窗
  $("jobPill").onclick = async () => {
    openModal($("logModal"));
    try {
      const j = await api("/api/job");
      S.lastJob = j;
      renderJobModal(j);
    } catch (e) {
      if (S.lastJob) renderJobModal(S.lastJob);
    }
  };
  $("logClose").onclick = () => (closeModal($("logModal")));
  $("logModal").onclick = (e) => { if (e.target === $("logModal")) closeModal($("logModal")); };

  $("btnCancelJob").onclick = async () => {
    const ok = await uiConfirm({
      title: "取消当前任务",
      message: "会在当前这一步做完后停下。已经写完盘的页会保留，不回滚；剩余页不再处理。",
      confirmText: "取消任务",
      danger: true,
    });
    if (!ok) return;
    try {
      const r = await api("/api/job/cancel", {});
      if (r && r.ok) toast("正在取消…");
      else toast((r && r.message) || "当前没有任务在跑");
    } catch (e) {
      toast(String(e.message), "error");
    }
  };

  $("btnShortcuts").onclick = () => (openModal($("shortcutsModal")));
  $("shortcutsClose").onclick = () => (closeModal($("shortcutsModal")));
  $("shortcutsModal").onclick = (e) => { if (e.target === $("shortcutsModal")) closeModal($("shortcutsModal")); };

  $("btnSettings").onclick = openSettings;
  $("settingsClose").onclick = () => (closeModal($("settingsModal")));
  $("settingsCancel").onclick = () => (closeModal($("settingsModal")));
  $("settingsSave").onclick = saveSettings;
  $("settingsModal").onclick = (e) => { if (e.target === $("settingsModal")) closeModal($("settingsModal")); };
  $("settingsTabs").querySelectorAll(".tab-btn").forEach((btn) => {
    btn.onclick = () => switchSettingsTab(btn.dataset.tab);
  });
  $("btnToggleKey").onclick = () => {
    const inp = $("cApiKey");
    const show = inp.type === "password";
    inp.type = show ? "text" : "password";
    $("btnToggleKey").textContent = show ? "隐藏" : "显示";
  };
  document.querySelectorAll(".preset-chip[data-preset]").forEach((chip) => {
    chip.onclick = () => {
      const p = chip.dataset.preset;
      if (p === "deepseek") {
        $("cBaseUrl").value = "https://api.deepseek.com/v1";
        $("cModel").value = "deepseek-chat";
      } else if (p === "openai") {
        $("cBaseUrl").value = "https://api.openai.com/v1";
        $("cModel").value = "gpt-4o-mini";
      } else if (p === "ollama") {
        $("cBaseUrl").value = "http://127.0.0.1:11434/v1";
        $("cModel").value = "qwen2.5:14b";
      }
    };
  });

  document.querySelectorAll("button.preset-chip[data-dpreset]").forEach((chip) => {
    chip.onclick = () => applyDetectPreset(chip.dataset.dpreset);
  });
  for (const id of Object.values(DETECT_FIELDS)) {
    const num = $(id);
    const rng = detectSlider(id);
    num.addEventListener("input", () => {
      if (rng && num.value !== "") {
        rng.value = num.value;
        paintDetectSlider(id);
      }
      syncDetectPreset();
    });
    if (rng) {
      rng.addEventListener("input", () => {
        num.value = rng.value;
        paintDetectSlider(id);
        syncDetectPreset();
      });
    }
  }

  // 页内目录浏览器
  $("browseClose").onclick = () => (closeModal($("browseModal")));
  $("browseUp").onclick = () => { if (S.browse.parent) browseTo(S.browse.parent); };
  $("browsePath").addEventListener("keydown", (e) => { if (e.key === "Enter") browseTo($("browsePath").value.trim()); });
  $("browsePick").onclick = async () => {
    closeModal($("browseModal"));
    await openDir(S.browse.path);
  };

  // 左栏筛选与搜索
  $("pageSearch").addEventListener("input", () => {
    S.search = $("pageSearch").value;
    renderPageList();
  });
  $("pageFilter").querySelectorAll(".filter-btn").forEach((btn) => {
    btn.onclick = () => {
      S.filter = btn.dataset.filter;
      $("pageFilter").querySelectorAll(".filter-btn").forEach((b) => b.classList.toggle("active", b === btn));
      renderPageList();
    };
  });
  $("btnCopyOut").onclick = async () => {
    if (!S.outDir) return;
    try {
      await navigator.clipboard.writeText(S.outDir);
      toast("已复制输出目录路径", "done");
    } catch (e) {
      toast(S.outDir);
    }
  };

  // 画布工具栏
  document.querySelectorAll(".segbtn[data-mode]").forEach((b) => {
    b.onclick = () => {
      S.mode = b.dataset.mode;
      updateModeButtons();
      if (S.mode === "out" && S.doc && !S.outExists) {
        toast("这一页还没有渲染成图，暂显示原图", "error");
      }
      drawCanvas();
    };
  });

  const startPeek = () => {
    if (!S.doc || !S.outExists) return;
    S.peeking = true;
    drawCanvas();
    updatePeekButton();
  };
  const endPeek = () => {
    if (!S.peeking) return;
    S.peeking = false;
    drawCanvas();
    updatePeekButton();
  };
  $("btnPeek").addEventListener("pointerdown", startPeek);
  window.addEventListener("pointerup", endPeek);
  $("btnPeek").addEventListener("pointerleave", endPeek);

  const savedOverlay = localStorage.getItem("mt.showOverlay");
  S.showOverlay = savedOverlay === null ? true : savedOverlay === "1";
  $("btnToggleOverlay").classList.toggle("on", S.showOverlay);
  $("btnToggleOverlay").onclick = () => {
    S.showOverlay = !S.showOverlay;
    localStorage.setItem("mt.showOverlay", S.showOverlay ? "1" : "0");
    $("btnToggleOverlay").classList.toggle("on", S.showOverlay);
    $("overlay").classList.toggle("overlay-hidden", !S.showOverlay && !S.addMode);
  };

  $("btnPrevPage").onclick = () => stepPage(-1);
  $("btnNextPage").onclick = () => stepPage(1);

  $("btnZoomFit").onclick = () => {
    S.zoomMode = "fit";
    applyCanvasZoom();
  };
  $("btnZoom100").onclick = () => setZoom(1);
  $("btnZoomIn").onclick = () => setZoom(S.zoom * 1.18);
  $("btnZoomOut").onclick = () => setZoom(S.zoom / 1.18);

  const syncAutoRenderDot = () => {
    const dot = $("autoRenderOffDot");
    const chk = $("chkAutoRender");
    if (dot && chk) dot.hidden = chk.checked;
  };
  const savedAuto = localStorage.getItem("mt.autoRender");
  $("chkAutoRender").checked = savedAuto === null ? true : savedAuto === "1";
  syncAutoRenderDot();
  const autoRenderRow = $("chkAutoRender").closest("label");
  if (autoRenderRow) {
    autoRenderRow.addEventListener("click", (e) => e.stopPropagation());
  }
  $("chkAutoRender").onchange = () => {
    localStorage.setItem("mt.autoRender", $("chkAutoRender").checked ? "1" : "0");
    syncAutoRenderDot();
    if ($("chkAutoRender").checked) scheduleAutoRender(60);
    else {
      cancelAutoRender();
      toast("已关闭自动渲染，可按 Ctrl+S 手动渲染");
    }
  };

  // 左右栏折叠控制
  const applyPaneCollapse = () => {
    const layout = document.querySelector(".layout");
    if (!layout) return;
    const hideSidebar = localStorage.getItem("mt.hideSidebar") === "1";
    const hideEditor = localStorage.getItem("mt.hideEditor") === "1";
    layout.classList.toggle("hide-sidebar", hideSidebar);
    layout.classList.toggle("hide-editor", hideEditor);
    const btnSb = $("btnToggleSidebar");
    const btnEd = $("btnToggleEditor");
    if (btnSb) btnSb.classList.toggle("on", !hideSidebar);
    if (btnEd) btnEd.classList.toggle("on", !hideEditor);
    if (S.doc) {
      applyCanvasZoom();
      setTimeout(applyCanvasZoom, 175);
    }
  };
  if ($("btnToggleSidebar")) {
    $("btnToggleSidebar").onclick = () => {
      const next = localStorage.getItem("mt.hideSidebar") !== "1";
      localStorage.setItem("mt.hideSidebar", next ? "1" : "0");
      applyPaneCollapse();
    };
  }
  if ($("btnToggleEditor")) {
    $("btnToggleEditor").onclick = () => {
      const next = localStorage.getItem("mt.hideEditor") !== "1";
      localStorage.setItem("mt.hideEditor", next ? "1" : "0");
      applyPaneCollapse();
    };
  }
  applyPaneCollapse();

  // 这个位置在 bindClick 定义之前，用空值判断代替（旧 HTML 缓存时不至于抛错中断后面的绑定）
  const btnReocrPage = $("btnReocrPage");
  if (btnReocrPage) {
    btnReocrPage.onclick = () => {
      if (pageActionMenu) pageActionMenu.hidden = true;
      reocrPage();
    };
  }
  $("btnRedetect").onclick = () => {
    if (pageActionMenu) pageActionMenu.hidden = true;
    redetect();
  };
  $("btnTranslatePage").onclick = translateCurrent;
  $("btnAddBox").onclick = () => setAddMode(!S.addMode);
  $("btnCancelAdd").onclick = () => setAddMode(false);
  $("addShapeSeg").onclick = (e) => {
    const b = e.target.closest("[data-shape]");
    if (!b) return;
    setAddShape(b.dataset.shape);
    if (addBoxAbort) addBoxAbort(); // 拖到一半切模式，把半截轨迹清掉
  };
  setAddShape(S.addShape);

  // 右栏概览动作
  $("btnPageDirH").onclick = () => applyDirectionAll("h");
  $("btnPageDirV").onclick = () => applyDirectionAll("v");
  $("btnEnableFree").onclick = async () => {
    if (!S.doc) return;
    let cnt = 0;
    S.doc.boxes.forEach((b) => {
      if (b.kind === "free" && !b.enabled) {
        b.enabled = true;
        cnt += 1;
      }
    });
    if (!cnt) {
      toast("本页没有未启用的建议框");
      return;
    }
    drawOverlay();
    renderOverview();
    await saveDoc();
    toast(`已启用 ${cnt} 个建议框`, "done");
  };

  // 右栏编辑器导航
  $("btnBackList").onclick = () => selectBox(null);
  $("btnPrevBox").onclick = () => stepBox(-1);
  $("btnNextBox").onclick = () => stepBox(1);

  // 排版方向 & 对齐
  $("fDirSeg").querySelectorAll(".segbtn").forEach((btn) => {
    btn.onclick = async () => {
      if (!S.doc || S.sel == null) return;
      setDirSeg(btn.dataset.dir);
      applyEditor();
      await quickRender();
    };
  });

  $("btnApplyDir").onclick = async () => {
    await applyDirectionAll($("fDirSeg").dataset.value || "h");
  };

  $("fAlignSeg").querySelectorAll(".segbtn").forEach((btn) => {
    btn.onclick = () => {
      if (!S.doc || S.sel == null) return;
      setAlignSeg(btn.dataset.align);
      applyEditor();
    };
  });

  // 字号加减与自动切换
  const nudgeSize = async (delta) => {
    if (!S.doc || S.sel == null) return;
    const b = S.doc.boxes.find((x) => x.id === S.sel);
    if (!b) return;
    const base = parseInt($("fSize").value || b.fit_size || "20", 10) || 20;
    const next = Math.max(4, Math.min(400, base + delta));
    S.sizeAuto = false;
    $("fSize").value = next;
    syncSizeAuto();
    applyEditor();
    await quickRender();
  };
  $("btnSizeDec").onclick = () => nudgeSize(-1);
  $("btnSizeInc").onclick = () => nudgeSize(1);

  $("fSize").addEventListener("input", () => {
    if (S.sizeAuto) {
      S.sizeAuto = false;
      syncSizeAuto();
    }
    applyEditor();
  });
  $("fSize").addEventListener("change", async () => {
    if (!S.doc || S.sel == null) return;
    if (!$("fSize").value.trim()) {
      S.sizeAuto = true;
      syncSizeAuto();
      applyEditor();
    }
    if (!S.sizeAuto) await quickRender();
  });

  $("btnSizeAuto").onclick = async () => {
    if (!S.doc || S.sel == null) return;
    const b = S.doc.boxes.find((x) => x.id === S.sel);
    if (!b) return;
    S.sizeAuto = true;
    $("fSize").value = b.fit_size || "";
    syncSizeAuto();
    applyEditor();
    await quickRender();
    syncSizeAuto();
  };

  $("btnResetArea").onclick = async () => {
    if (!S.doc || S.sel == null) return;
    const id = S.sel;
    const b = S.doc.boxes.find((x) => x.id === id);
    if (!b) return;
    if (b.style) delete b.style.area;
    delete S.areas[String(id)];
    try {
      if (!(await saveDoc())) return;
      const q = `/api/page?dir=${encodeURIComponent(S.dir)}&name=${encodeURIComponent(S.cur)}&prepare=0`;
      const d = await api(q);
      S.doc = d.doc;
      S.areas = d.areas || {};
      selectBox(id);
      const hasText = S.doc.boxes.some((x) => x.enabled && (x.tgt_text || "").trim());
      if (hasText) await quickRender();
      toast("已改回按气泡自动排版", "done");
    } catch (e) {
      toast(String(e.message), "error");
    }
  };

  $("btnResetOffset").onclick = () => {
    if (!S.doc || S.sel == null) return;
    $("fDx").value = 0;
    $("fDy").value = 0;
    applyEditor();
  };

  ["fKind", "fEnabled", "fSrc", "fTgt", "fAlign", "fInset",
    "fSpacing", "fDx", "fDy", "fFont", "fColor", "fBgAuto", "fBg"].forEach((id) => {
    const el = $(id);
    el.addEventListener("change", () => applyEditor());
    el.addEventListener("input", (e) => {
      if (e.isComposing) return;
      applyEditor();
    });
  });

  // 「处理 / 跳过」开关立刻落盘。自动渲染关掉时 applyEditor 不会触发保存，
  // 之后补框 / 重新渲染拿到的是磁盘上的旧状态，会把这次开关盖回去。
  $("fEnabled").addEventListener("change", () => { saveDoc(); });

  $("fBgAuto").addEventListener("change", () => {
    $("fBg").disabled = $("fBgAuto").checked;
  });

  $("btnCopySrc").onclick = async () => {
    const txt = $("fSrc").value;
    if (!txt) return;
    try {
      await navigator.clipboard.writeText(txt);
      toast("已复制原文", "done");
    } catch (e) {
      toast("复制失败", "error");
    }
  };

  $("btnReocr").onclick = async () => {
    if (S.sel == null) return;
    const btn = $("btnReocr");
    if (btn.dataset.busy === "1") return;
    const id = S.sel;
    const page = S.cur;
    btn.dataset.busy = "1";
    btn.disabled = true;
    btn.textContent = "识别中…";
    try {
      // 任务运行中 saveDoc 会返回 false（后端此时也回 409），
      // 以前不看返回值照发 OCR，界面表现就是「点了没反应」。
      if (!(await saveDoc())) return;
      const r = await api("/api/page/ocr", { dir: S.dir, name: page, box_id: id });
      if (S.sel !== id || S.cur !== page) return;
      $("fSrc").value = r.text || "";
      applyEditor();
      toast("已更新识别原文", "done");
    } catch (e) {
      toast(String(e.message), "error");
    } finally {
      btn.dataset.busy = "";
      btn.disabled = false;
      btn.textContent = "重识别";
    }
  };

  // 单框重翻译：只打一次接口，整页其它框的译文不动
  $("btnRetrans").onclick = async () => {
    if (!S.doc || S.sel == null) return;
    const btn = $("btnRetrans");
    if (btn.dataset.busy === "1") return;
    const id = S.sel;
    const page = S.cur;
    if (!($("fSrc").value || "").trim()) {
      toast("这个框还没有原文，先识别或手填原文", "error");
      return;
    }
    btn.dataset.busy = "1";
    btn.disabled = true;
    btn.textContent = "翻译中…";
    try {
      if (!(await saveDoc())) return;   // 后端读的是磁盘，先把刚手改的原文落盘
      const r = await api("/api/page/translate", { dir: S.dir, name: page, box_id: id });
      // 期间切了页或切了框：后端已经存好了，但别把译文写进别人身上
      if (S.sel !== id || S.cur !== page) return;
      if (r && typeof r.updated_at === "number") S.doc.updated_at = r.updated_at;
      $("fTgt").value = r.zh || "";
      applyEditor(true);
      await quickRender();
      toast("已重新翻译 #" + id, "done");
    } catch (e) {
      toast(String(e.message), "error");
    } finally {
      btn.dataset.busy = "";
      btn.disabled = false;
      btn.textContent = "重翻译";
      const b = S.doc && S.doc.boxes.find((x) => x.id === S.sel);
      if (b) btn.disabled = !(b.src_text || "").trim();
    }
  };

  // 原文是空的就没得翻；手填之后要立刻可用
  $("fSrc").addEventListener("input", () => {
    const btn = $("btnRetrans");
    if (btn.dataset.busy === "1") return;
    btn.disabled = !($("fSrc").value || "").trim();
  });

  $("btnDelete").onclick = () => deleteSelectedBoxes();

  // 批量操作条（框选多个框时出现）。用空值保护：万一浏览器缓存的 HTML 还是旧的
  // （缺这几个节点），一个 TypeError 会把 bind() 后面所有绑定——包括键盘快捷键——全废掉。
  const bindClick = (id, fn) => {
    const el = $(id);
    if (el) el.onclick = fn;
  };
  bindClick("btnMultiDelete", () => deleteSelectedBoxes());
  bindClick("btnMultiClear", () => selectBox(null));
  bindClick("btnMultiEnable", () => setSelectedEnabled(true));
  bindClick("btnMultiDisable", () => setSelectedEnabled(false));

  $("pageImg").addEventListener("load", () => {
    const img = $("pageImg");
    if (!S.doc) return;
    if (img.naturalWidth && (S.doc.width !== img.naturalWidth || S.doc.height !== img.naturalHeight)) {
      S.doc.width = img.naturalWidth;
      S.doc.height = img.naturalHeight;
      $("overlay").setAttribute("viewBox", `0 0 ${S.doc.width} ${S.doc.height}`);
      applyCanvasZoom();
      drawOverlay();
    }
  });

  // 键盘快捷键
  document.addEventListener("keydown", (e) => {
    const t = e.target;
    const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" ||
      t.tagName === "SELECT" || t.isContentEditable);
    const anyModalOpen = !["browseModal", "settingsModal", "logModal", "shortcutsModal", "confirmModal", "glossaryModal"]
      .every((id) => $(id).hidden);

    // 钢笔的 Backspace / Enter / Esc 先交给补框逻辑；Esc 在还没落点时返回 false，继续走下面的退出
    if (S.addMode && addBoxKey && addBoxKey(e)) {
      e.preventDefault();
      return;
    }

    if (e.key === "Escape") {
      setAddMode(false);
      $("recentMenu").hidden = true;
      $("runMenu").hidden = true;
      if ($("pageActionMenu")) $("pageActionMenu").hidden = true;
      closePageContextMenu();
      if (!$("browseModal").hidden) closeModal($("browseModal"));
      if (!$("settingsModal").hidden) closeModal($("settingsModal"));
      if (!$("logModal").hidden) closeModal($("logModal"));
      if (!$("shortcutsModal").hidden) closeModal($("shortcutsModal"));
      if (!$("glossaryModal").hidden) closeModal($("glossaryModal"));
      if (typing && t.blur) t.blur();
      return;
    }

    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      renderCurrent();
      return;
    }

    if (typing || anyModalOpen || e.ctrlKey || e.metaKey || e.altKey) return;

    // 空格：按住看原图/成图。要吞掉默认行为——长按会连续触发 keydown，
    // 只要有一次没 preventDefault，浏览器就会把页面往下滚一屏。
    if (e.code === "Space") {
      e.preventDefault();
      if (!e.repeat && S.doc && S.outExists && !S.peeking) startPeek();
      return;
    }

    const k = e.key.toLowerCase();
    // N：进补框；已经在补框里就切「矩形 ↔ 钢笔」。工具选择记在 localStorage（mt.addShape），
    // 所以每次进来都直接沿用上次那个，不用重新挑；退出补框统一用 Esc。
    if (k === "n") {
      e.preventDefault();
      if (e.repeat) return;             // 按住不放会来回切工具
      if (!S.doc) { toast("先打开一页再补框", "error"); return; }
      if (!S.addMode) {
        setAddMode(true);               // 不传 shape：沿用上一次的补框工具
        toast(S.addShape === "pen"
          ? "已进入钢笔补框：逐点点出轮廓，点回起点 / 双击 / 回车闭合（Esc 退出）"
          : "已进入补框模式：在图上拖出矩形（Esc 退出）");
      } else {
        setAddShape(S.addShape === "pen" ? "rect" : "pen");
        toast(S.addShape === "pen"
          ? "已切到钢笔补框：逐点点出轮廓，点回起点 / 双击 / 回车闭合（再按 N 切回矩形）"
          : "已切到矩形补框：在图上拖出矩形（再按 N 切回钢笔）");
      }
    } else if (k === "e") {
      if (!S.doc || S.sel == null) return;
      e.preventDefault();
      if (S.selSet.size > 1) {
        // 框选了多个：E 应该是「整批切换」，而不是只翻锚点框
        const picked = selectedBoxes();
        const allOn = picked.every((b) => b.enabled);
        setSelectedEnabled(!allOn);
      } else {
        $("fEnabled").checked = !$("fEnabled").checked;
        applyEditor();
        saveDoc();
      }
    } else if (k === "d") {
      // D = 删除选中框（框选后一次删掉一整批）
      if (!S.doc) return;
      e.preventDefault();
      if (!S.selSet.size) {
        toast("先选中文框再按 D（在画布空白处按住左键拖可批量选）");
        return;
      }
      deleteSelectedBoxes();
    } else if (k === "t") {
      if (!S.doc || S.sel == null) return;
      e.preventDefault();
      $("btnRetrans").click();
    } else if (k === "h") {
      e.preventDefault();
      $("btnToggleOverlay").click();
    } else if (e.key === "[") {
      e.preventDefault();
      stepBox(-1);
    } else if (e.key === "]") {
      e.preventDefault();
      stepBox(1);
    } else if (e.key === "PageUp") {
      e.preventDefault();
      stepPage(-1);
    } else if (e.key === "PageDown") {
      e.preventDefault();
      stepPage(1);
    } else if (e.key === "0") {
      e.preventDefault();
      S.zoomMode = "fit";
      applyCanvasZoom();
    } else if (e.key === "=" || e.key === "+") {
      e.preventDefault();
      setZoom(S.zoom * 1.18);
    } else if (e.key === "-") {
      e.preventDefault();
      setZoom(S.zoom / 1.18);
    } else if (e.key === "?") {
      e.preventDefault();
      const m = $("shortcutsModal");
      if (m.hidden || m.classList.contains("closing")) openModal(m);
      else closeModal(m);
    }
  });

  document.addEventListener("keyup", (e) => {
    if (e.code !== "Space") return;
    // 焦点停在按钮上时，Space 抬起还会顺手 click 一次（比如又点了一遍「适应」）
    const t = e.target;
    const typing = t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" ||
      t.tagName === "SELECT" || t.isContentEditable);
    if (!typing) e.preventDefault();
    if (S.peeking) endPeek();
  });

  // 按住空格的时候切走窗口，keyup 收不到，预览会一直卡在另一张图上
  window.addEventListener("blur", () => {
    if (S.peeking) endPeek();
    closePageContextMenu();
  });

  setupAddBox();
  setupViewportInteractions();
}

function stepPage(delta) {
  if (!S.pages.length || !S.cur) return;
  const idx = S.pages.findIndex((p) => p.name === S.cur);
  const next = idx + delta;
  if (next >= 0 && next < S.pages.length) {
    loadPage(S.pages[next].name);
  }
}

async function boot() {
  bind();
  const h = await refreshHealth();
  if (h && h.fonts === 0) {
    toast("系统里没找到中文字体，嵌字会失败", "error");
  }
  // 窗口可能是复用已有服务打开的，那边可能正跑着批量任务
  try {
    const j = await api("/api/job");
    if (j && j.running) waitJob(null);
  } catch (e) {
    /* 服务刚起时忽略 */
  }

  const params = new URLSearchParams(location.search);
  const q = params.get("dir");
  if (q) {
    const pg = params.get("page");
    await openDir(q, pg);
    const bx = parseInt(params.get("box") || "", 10);
    if (bx && S.doc && S.doc.boxes.some((b) => b.id === bx)) selectBox(bx);
  }
}

boot();
