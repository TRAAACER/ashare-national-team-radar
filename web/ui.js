/* 页面级资源由同一处管理。只取消过期的读取，已经提交的写操作不自动重放。 */
function cancelViewReads(view) {
  if (view === "overview") {
    dashboardRequests.cancel();
    $("view-overview").setAttribute("aria-busy", "false");
  } else if (view === "journal") {
    clearTimeout(journalTimer);
    journalRequests.cancel();
    $("journal-list").setAttribute("aria-busy", "false");
  } else if (view === "holdings") {
    holdingsRequests.cancel();
    $("view-holdings").setAttribute("aria-busy", "false");
  } else if (view === "settings") {
    settingsRequests.cancel();
    historyRequests.cancel();
  }
  closeLogDrawer(); // 包括详情尚未返回的情形
  hideDialog("method-modal");
}

function refreshView() {
  if (state.currentView === "overview") return loadDashboard();
  if (state.currentView === "journal") return loadJournal();
  if (state.currentView === "holdings") return loadHoldingsAndAnnouncements();
  if (state.currentView === "settings" && !settingsSaving) return loadSettings();
}

// 保留已有快照时明确标出刷新失败，避免 toast 消失后误当成最新结果。
function readError(view, message = "", retry = refreshView, key = view) {
  const id = "read-error-" + key;
  $(id)?.remove();
  if (!message) return;
  const line = document.createElement("div");
  line.id = id;
  line.className = "read-error";
  line.setAttribute("role", "alert");
  line.textContent = message;
  if (retry) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn";
    button.textContent = "重试";
    button.onclick = async () => {
      button.disabled = true;
      try { await retry(); } finally { button.disabled = false; }
    };
    line.append(button);
  }
  $("view-" + view).querySelector(".page-header").after(line);
}

// 抽屉和说明窗互斥。恢复焦点时，日志分页/刷新可能已替换原有卡片。
let activeDialog = null;
let previousFocus;
function showDialog(id, initialFocus) {
  if (activeDialog && activeDialog !== $(id)) return;
  if (!activeDialog) previousFocus = document.activeElement;
  activeDialog = $(id);
  activeDialog.classList.remove("hidden");
  document.querySelector(".app-shell").inert = true;
  $(initialFocus).focus({ preventScroll: true });
}

function hideDialog(id) {
  if (activeDialog !== $(id)) return;
  activeDialog.classList.add("hidden");
  activeDialog = null;
  document.querySelector(".app-shell").inert = false;
  const date = previousFocus?.dataset?.date;
  const replacement = date && Array.from(document.querySelectorAll(".journal-card"))
    .find(card => card.dataset.date === date);
  const target = previousFocus?.isConnected && previousFocus !== document.body ? previousFocus : replacement;
  (target || document.querySelector(".nav-item.active"))?.focus({ preventScroll: true });
  previousFocus = null;
}

function dialogKey(event) {
  if (event.key === "Escape") {
    if (activeDialog === $("method-modal")) hideDialog("method-modal");
    else closeLogDrawer();
    return;
  }
  if (!activeDialog || event.key !== "Tab") return;
  const controls = Array.from(activeDialog.querySelectorAll("button, input, textarea, a[href], [tabindex='0']"))
    .filter(el => !el.disabled && el.getClientRects().length);
  const first = controls[0], last = controls[controls.length - 1];
  if (first && document.activeElement === (event.shiftKey ? first : last)) {
    event.preventDefault();
    (event.shiftKey ? last : first).focus();
  }
}

function disposeChart(name) {
  const chart = state.charts[name];
  delete state.charts[name];
  chart?.dispose();
}

function drawChart(name, items, empty, render) {
  const dom = $("chart-" + name);
  function placeholder(message) {
    disposeChart(name);
    const note = document.createElement("div");
    note.className = "empty-state";
    note.textContent = message;
    dom.replaceChildren(note);
  }
  if (!items.length) return placeholder(empty);
  if (typeof echarts === "undefined") return placeholder("图表组件未加载，请检查本地安装文件");
  if (!dom.clientWidth || !dom.clientHeight) return; // 切回页面会重新请求
  try {
    if (!state.charts[name]) dom.replaceChildren();
    render();
  } catch {
    // 失败时不能让上一次的图表继续对应本次的新日期。
    placeholder("图表显示失败，请重新进入此页");
  }
}

let resizeFrame;
function scheduleResize() {
  if (resizeFrame) return;
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = null;
    for (const chart of Object.values(state.charts)) {
      const { clientWidth: w, clientHeight: h } = chart.getDom();
      if (w && h && (chart.getWidth() !== w || chart.getHeight() !== h)) chart.resize();
    }
  });
}

let statusTimer;
let statusFailures = 0;
let lastDetailedStatus = 0;
let lastSnapshot;
let pageStopped = false;

function pausePolling() {
  clearTimeout(statusTimer);
  statusRequests.cancel();
  statusPending = false;
}

function scheduleStatus() {
  clearTimeout(statusTimer);
  if (pageStopped || document.hidden || syncPending) return;
  const delay = statusFailures ? Math.min(30000, 2500 * 2 ** statusFailures)
    : state.wasRunning ? 2500 : 10000;
  statusTimer = setTimeout(pollStatus, delay);
}

function bindLifecycle() {
  const observer = typeof ResizeObserver === "function" ? new ResizeObserver(scheduleResize) : null;
  const observe = () => document.querySelectorAll(".chart-box").forEach(node => observer?.observe(node));
  observe();
  window.addEventListener("resize", scheduleResize);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) pausePolling();
    else if (!pageStopped) {
      pollStatus();
      scheduleResize();
    }
  });
  window.addEventListener("pagehide", () => {
    pageStopped = true;
    pausePolling();
    clearTimeout(showToast._timer);
    $("app-toast").classList.add("hidden");
    cancelViewReads(state.currentView);
    observer?.disconnect();
    cancelAnimationFrame(resizeFrame);
    resizeFrame = null;
    Object.keys(state.charts).forEach(disposeChart);
  });
  window.addEventListener("pageshow", event => {
    if (!event.persisted) return;
    pageStopped = false;
    observe();
    refreshView();
    pollStatus(true);
  });
}
