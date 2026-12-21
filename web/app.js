/* 国家队动向监控 (GJDJK) 前端交互逻辑 v5.0.1 */

const state = {
  currentView: "overview",
  trendDays: 60,
  selectedBenchmark: "000300",
  flowScope: "GROUP",
  flowMetric: "NT", // 默认展示国家队估算买卖量，可选 POOL（全池净申赎）
  selectedDate: null,
  selectedGroupFilter: "ALL",
  dashboardData: null,
  journalVerdict: "ALL",
  journalItems: [],
  journalTotal: 0,
  journalOffset: 0,
  journalPageSize: 100,
  scaleBsPct: 0.65,
  drawerDate: null,
  charts: {},
  wasRunning: false,
};

const statusRequests = requestLane();
const dashboardRequests = requestLane();
const journalRequests = requestLane();
const drawerRequests = requestLane();
const holdingsRequests = requestLane();
const historyRequests = requestLane();
const settingsRequests = requestLane();
let journalQuery = null;
let journalTimer;
let committedDashboard = null;
let syncPending = false;
let statusPending = false;
let settingsReady = false;
let settingsSaving = false;
let editRevision = 0;

const LAMP_WEIGHT_LABELS = {
  nt_flow_signal: "35%",
  inventory_evidence: "20%",
  control_residual: "15%",
  primary_efficiency: "15%",
  counter_cyclical_context: "15%",
};

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function $(id) {
  return document.getElementById(id);
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
}

function safeHttpUrl(url) {
  const s = String(url ?? "").trim();
  if (/[\u0000-\u001f\u007f]/.test(s)) return "#";
  if (!/^https?:\/\/[^/]/i.test(s) || /[\\\s]/.test(s)) return "#";
  try {
    const parsed = new URL(s);
    if (parsed.hostname && !parsed.username && !parsed.password) return parsed.href;
  } catch (_) {
    // 无效公告链接只展示标题。
  }
  return "#";
}

function isFiniteNum(v) {
  return (typeof v === "number" || (typeof v === "string" && v.trim() !== "")) && Number.isFinite(Number(v));
}

const RAW_ENUM_DISPLAY_MAP = {
  STRONG_BUY: "大额买入",
  MODERATE_BUY: "温和买入",
  STRONG_SELL: "大额卖出",
  MODERATE_SELL: "温和卖出",
  ROTATION: "跨宽基调仓",
  UNCERTAIN: "分歧观察",
  CONFLICT: "证据冲突",
  ANOMALY_NEW_CHANNEL: "新通道候选",
  WAVE_PULLBACK: "波段内波动",
  ISOLATED_FLOW: "零星申赎",
  HIGH_EVIDENCE_CORE: "高证据核心",
  PRELIM_WATCH: "放量待核实",
  SHARES_PARTIAL: "部分份额",
  STRUCT_ONLY: "结构兜底",
  STRUCT_BOUND_INIT: "比例截顶",
  B_CANDIDATE: "观察候选",
  FEEDER_QUARTERLY: "联接季报",
};

function cleanCopy(str) {
  let s = String(str ?? "");
  if (!s) return s;
  s = s
    .replace(/（原账面口径[^）]*）/g, "")
    .replace(/\bV4_LOCKED(?:_wcap)?\b/g, "保守测算")
    .replace(/\bLayer\s*[12]\b/g, "模型")
    .replace(/\bR_ff\b/g, "对照资金差")
    .replace(/\bnp-cnotice\b/g, "基金公告")
    .replace(/\bcyrjg\b/g, "机构持仓")
    .replace(/\bgmbd\b/g, "申赎数据")
    .replace(/\bK_c\/C\b|\bK\/C\b/g, "对冲比")
    .replace(/H_t\s*\[L\s*~\s*U\]/g, "持仓区间")
    .replace(/\bm_buy\b|\bm_sell\b/g, "情景系数")
    .replace(/[①②③]/g, "")
    .replace(/异动共振强度|异常信号强度/g, "信号强度")
    .replace(/9\s*情景/g, "情景")
    .replace(/12\s*核/g, "核心池")
    .replace(/绝不|永不/g, "暂不");
  s = s.replace(
    /\b(STRONG_BUY|MODERATE_BUY|STRONG_SELL|MODERATE_SELL|WAVE_PULLBACK|ISOLATED_FLOW|HIGH_EVIDENCE_CORE|PRELIM_WATCH|SHARES_PARTIAL|STRUCT_ONLY|STRUCT_BOUND_INIT|B_CANDIDATE|FEEDER_QUARTERLY)\b/g,
    (m) => RAW_ENUM_DISPLAY_MAP[m] || m
  );
  return s;
}

function showToast(msg, duration = 2600) {
  const el = $("app-toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), duration);
}

function fmtSignedYi(val, digits = 1) {
  if (!isFiniteNum(val)) return "--";
  const sign = val > 0 ? "+" : "";
  return `${sign}${Number(val).toFixed(digits)}亿`;
}

function fmtPct(val) {
  if (!isFiniteNum(val)) return "--";
  const sign = val > 0 ? "+" : "";
  return `${sign}${Number(val).toFixed(2)}%`;
}

function ntIntervalDirection(low, high, verdictCode = null) {
  if (low === null || high === null || low === undefined || high === undefined) return "flat";
  if (verdictCode === "UNCERTAIN") return "mixed";
  // 避免把平静小额跨零日标为分歧（仅当单侧跨零幅度显著 >= 12亿 或后端明确判 UNCERTAIN 时才标 mixed）
  if (low < -0.05 && high > 0.05) {
    return Math.max(Math.abs(low), Math.abs(high)) >= 12.0 ? "mixed" : "flat";
  }
  if (low >= -0.05 && high > 0.05) return "buy";
  if (high <= 0.05 && low < -0.05) return "sell";
  return "flat";
}

function ntDirColorClass(dir) {
  if (dir === "buy") return "text-red";
  if (dir === "sell") return "text-green";
  return "text-muted";
}

function fmtNtRange(low, high, verdictCode = null) {
  if (!isFiniteNum(low) || !isFiniteNum(high)) {
    return "份额待披露";
  }
  low = Number(low);
  high = Number(high);
  const dir = ntIntervalDirection(low, high, verdictCode);
  if (dir === "mixed") {
    return `情景分歧 ${low.toFixed(1)} ~ +${high.toFixed(1)}亿`;
  }
  if (dir === "sell") {
    return `净卖 ${Math.abs(Math.min(0, high)).toFixed(1)} ~ ${Math.abs(low).toFixed(1)}亿`;
  }
  if (dir === "buy") {
    return `净买 ${Math.max(0, low).toFixed(1)} ~ ${high.toFixed(1)}亿`;
  }
  if (low < -0.05 && high > 0.05) {
    return `窄幅 ${low.toFixed(1)} ~ +${high.toFixed(1)}亿`;
  }
  return "基本未动 (0.0亿)";
}

function fmtShortNtBlock(low, high, netFlow, mid = null) {
  if (netFlow === null || netFlow === undefined) return "待份额";
  if (!isFiniteNum(low) || !isFiniteNum(high)) {
    return Math.abs(netFlow) < 1.0 ? "基本未动" : fmtSignedYi(netFlow, 1);
  }
  low = Number(low);
  high = Number(high);
  const dir = ntIntervalDirection(low, high);
  const hasMid = isFiniteNum(mid);
  if (dir === "mixed") {
    return hasMid
      ? `分歧 ${fmtSignedYi(mid, 1)} [${low.toFixed(0)}~+${high.toFixed(0)}]`
      : `分歧 ${low.toFixed(1)}~+${high.toFixed(1)}亿`;
  }
  if (Math.abs(low) < 0.8 && Math.abs(high) < 0.8 && (!hasMid || Math.abs(mid) < 0.8)) {
    return "基本未动";
  }
  if (hasMid) {
    const loS = `${low >= 0 ? "+" : ""}${Number(low).toFixed(0)}`;
    const hiS = `${high >= 0 ? "+" : ""}${Number(high).toFixed(0)}`;
    return `${fmtSignedYi(mid, 1)} [${loS}~${hiS}]`;
  }
  if (dir === "buy") {
    return `估买 ${Math.max(0, low).toFixed(1)}~${high.toFixed(1)}亿`;
  }
  if (dir === "sell") {
    return `估卖 ${Math.abs(Math.min(0, high)).toFixed(1)}~${Math.abs(low).toFixed(1)}亿`;
  }
  return "基本未动";
}

function flowColorClass(val) {
  if (val === null || val === undefined) return "text-muted";
  if (val > 0.05) return "text-red";
  if (val < -0.05) return "text-green";
  return "";
}

function verdictStyleClass(code) {
  if (["STRONG_BUY", "MODERATE_BUY"].includes(code)) return "buy";
  if (["STRONG_SELL", "MODERATE_SELL"].includes(code)) return "sell";
  if (code === "ROTATION") return "rotation";
  if (code === "WAVE_PULLBACK") return "pullback";
  if (code === "ANOMALY_NEW_CHANNEL") return "candidate";
  if (code === "CONFLICT") return "conflict";
  if (["PRELIM_RESCUE", "PRELIM_SELL", "PRELIM_WATCH", "UNCERTAIN", "SHARES_PARTIAL", "STEALTH_BUY_CLUE", "STEALTH_SELL_CLUE"].includes(code)) return "prelim";
  return "quiet";
}

function stageBadge(stage, meta) {
  if (stage === "VERIFIED") return { text: "份额已核实", cls: "verified" };
  if (stage === "SHARES_PARTIAL") {
    const pct = meta?.completeness_pct;
    return { text: pct ? `部分份额 (${pct}%) · 待补全` : "部分份额已出 · 待补全", cls: "partial" };
  }
  return { text: "盘面初判 · 待份额", cls: "" };
}

function fmtVolumeDesc(ratio) {
  if (!isFiniteNum(ratio)) return "--";
  ratio = Number(ratio);
  if (ratio >= 2.2) return `巨量(${ratio.toFixed(1)}倍)`;
  if (ratio >= 1.25) return `放量 +${Math.round((ratio - 1) * 100)}%`;
  if (ratio >= 0.8) return "量能常态";
  return `缩量 -${Math.round((1 - ratio) * 100)}%`;
}

function getWeekday(dateStr) {
  const dt = new Date(dateStr + "T00:00:00Z");
  return Number.isNaN(dt.getTime()) || dt.toISOString().slice(0, 10) !== dateStr ? "" : WEEKDAYS[dt.getUTCDay()];
}

function syncScopeControls() {
  const isSseComposite = state.selectedBenchmark === "000001";
  const btnGroup = $("btn-scope-group");
  if (btnGroup) {
    btnGroup.disabled = isSseComposite;
    btnGroup.title = isSseComposite ? "上证指数无单一对应宽基组，仅支持全宽基合计" : "查看所选指数对应宽基组";
  }
  if (isSseComposite && state.flowScope === "GROUP") {
    state.flowScope = "ALL";
  }
  $("trend-scope-tabs").querySelectorAll(".seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.scope === state.flowScope);
  });
}

/* ==================== 导航与初始化 ==================== */
function switchView(viewName) {
  if (viewName !== state.currentView) cancelViewReads(state.currentView);
  state.currentView = viewName;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
    if (btn.dataset.view === viewName) btn.setAttribute("aria-current", "page");
    else btn.removeAttribute("aria-current");
  });
  document.querySelectorAll(".view").forEach((sec) => {
    sec.classList.toggle("active", sec.id === `view-${viewName}`);
  });

  refreshView();
  scheduleResize();
}

/* ==================== 后台同步状态轮询 ==================== */
function updateSyncButtons() {
  for (const id of ["btn-sync-now", "btn-force-resync", "btn-refresh-holdings", "btn-health-resync"]) {
    const button = $(id);
    if (button) button.disabled = syncPending || state.wasRunning;
  }
}

async function pollStatus(refresh = false) {
  if ((statusPending && !refresh) || syncPending || pageStopped || document.hidden) return;
  clearTimeout(statusTimer);
  const full = refresh || Date.now() - lastDetailedStatus >= 60000;
  const request = statusRequests.begin();
  statusPending = true;
  try {
    const st = await apiGet(full ? "/api/status" : "/api/status?brief=true", { ...request.options, timeoutMs: 10000 });
    if (!request.current() || syncPending) return;
    if (typeof st?.is_running !== "boolean") throw new Error("同步状态不完整");
    const dot = $("sidebar-status-dot");
    const txt = $("sidebar-status-text");
    const banner = $("sync-banner");

    $("nav-log-count").textContent = st.total_logs ?? 0;
    $("sidebar-latest-date").textContent = `最新交易日：${st.latest_trade_date || "尚无数据"}`;
    if (st.autostart_info) {
      lastDetailedStatus = Date.now();
      const ai = st.autostart_info;
      $("sidebar-autostart").textContent = ai.mode === "unavailable"
        ? "定时巡检：状态暂不可用"
        : ai.enabled
        ? `定时巡检：周一至五 ${ai.schedule_time || "22:30"}`
        : "定时巡检：未开启";
    }

    // 渲染顶部数据源健康预警条（仅有严重 error/warning 故障时显现，平时完全隐藏）
    const health = st.health || {};
    const hBanner = $("health-banner");
    const errIssues = (health.issues || []).filter((i) => i.severity === "error" || i.severity === "warning");
    if (hBanner) {
      if (errIssues.length) {
        hBanner.classList.remove("hidden");
        $("health-banner-title").textContent = `⚠ 数据源异常预警：${errIssues[0].title}`;
        $("health-banner-detail").textContent = `${errIssues[0].detail} ${errIssues[0].action_hint || ""}`;
      } else {
        hBanner.classList.add("hidden");
      }
    }

    if (st.is_running) {
      dot.className = "status-dot running";
      txt.textContent = "正在同步...";
      banner.classList.remove("hidden");
      $("sync-banner-text").textContent = st.message || "正在更新数据...";
      const progress = Math.min(100, Math.max(0, Number(st.progress) || 0));
      $("sync-banner-pct").textContent = `${progress}%`;
      $("sync-progress-fill").style.width = `${progress}%`;
      state.wasRunning = true;
    } else {
      banner.classList.add("hidden");
      if (st.last_error || errIssues.length) {
        dot.className = "status-dot error";
        txt.textContent = errIssues.length ? "数据源异常预警" : "上次同步异常";
      } else {
        dot.className = "status-dot";
        txt.textContent = "本地已同步";
      }
      // 后台切回或空闲轮询间隙内，可能错过一次完整同步。
      const snapshot = JSON.stringify([st.last_run_at, st.latest_trade_date, st.total_logs]);
      const changed = lastSnapshot !== undefined && snapshot !== lastSnapshot;
      lastSnapshot = snapshot;
      const finished = state.wasRunning;
      state.wasRunning = false;
      if (finished) showToast(st.last_error || st.message || "同步更新完成");
      if ((finished || changed) && state.currentView !== "settings") refreshView();
    }
    statusFailures = 0;
  } catch (e) {
    if (!request.current()) return;
    statusFailures++;
    $("sync-banner").classList.add("hidden");
    $("sidebar-status-dot").className = "status-dot error";
    $("sidebar-status-text").textContent = "状态读取失败，正在重试";
  } finally {
    if (request.current()) {
      statusPending = false;
      updateSyncButtons();
      scheduleStatus();
    }
  }
}

/* ==================== 视图 1：今日全景 ==================== */
async function loadDashboard() {
  let rendering = false;
  const request = dashboardRequests.begin();
  $("view-overview").setAttribute("aria-busy", "true");
  try {
    syncScopeControls();
    const q = new URLSearchParams({
      days: String(state.trendDays),
      benchmark: state.selectedBenchmark,
      flow_scope: state.flowScope,
    });
    if (state.selectedDate) q.set("trade_date", state.selectedDate);
    const data = await apiGet(
      `/api/dashboard?${q.toString()}`,
      request.options
    );
    if (!request.current()) return;
    if (!Array.isArray(data?.trend) || !Array.isArray(data.available_dates)) throw new Error("看板数据不完整");
    if (state.selectedDate && data.latest?.trade_date !== state.selectedDate) {
      throw new Error("未找到所选日期对应的快照");
    }
    if (data.flow_scope && data.flow_scope !== state.flowScope) {
      state.flowScope = data.flow_scope;
      syncScopeControls();
    }

    rendering = true;
    renderDashboard(data);
    rendering = false;
    state.dashboardData = data;
    committedDashboard = {
      selectedDate: state.selectedDate,
      selectedBenchmark: state.selectedBenchmark,
      trendDays: state.trendDays,
      flowScope: state.flowScope,
    };
    readError("overview");
  } catch (e) {
    if (e?.name === "AbortError" || !request.current()) return;
    // 请求失败时还原到最后一个成功快照，避免日期/基准控件与旧结论错配。
    if (committedDashboard) {
      Object.assign(state, committedDashboard);
      // 仅响应已开始绘制时回滚 DOM，读取失败时无需重建图表和表格。
      if (rendering) renderDashboard(state.dashboardData);
      $("overview-date-select").value = state.dashboardData?.latest?.trade_date || "";
      $("trend-benchmark-select").value = state.selectedBenchmark;
      $("trend-range-tabs").querySelectorAll(".seg-btn").forEach((btn) =>
        btn.classList.toggle("active", Number(btn.dataset.days) === state.trendDays));
      syncScopeControls();
    }
    readError("overview", "看板未更新，请重试。");
    showToast("加载看板失败：" + e.message);
  } finally {
    if (request.current()) $("view-overview").setAttribute("aria-busy", "false");
  }
}

function renderDashboard(data) {
  // 动态同步配置中的标的池数量
  if (data.etf_total_count) {
    const asOfNote = data.as_of_date && state.selectedDate ? ` · 统计截止 ${data.as_of_date}` : "";
    $("overview-subtitle").textContent = `跟踪沪深 ${data.etf_total_count} 只宽基 ETF 资金流与国家队动向${asOfNote}`;
    $("etf-table-desc").textContent = `覆盖 ${data.etf_total_count} 只主力宽基 ETF（* 表示估算成交额）`;
  }

  renderDateSelector(data.available_dates || [], data.latest?.trade_date);
  renderHero(data.latest);
  renderGroupBlocks(data.latest?.group_flows || []);
  renderWindowStats(data.window_stats, data.as_of_date);
  renderLamps(data.latest?.lamps || []);
  renderSidecarEvidence(data.sidecar_evidence || null, data.latest_ready_sidecar || null, data.latest || null);
  // 图表独立容错，避免图表组件异常阻断下方 ETF 明细表渲染
  renderTrendChart(data.trend || [], data.benchmark_selected, data.flow_scope, data.groups_meta || [], data.missing_flow_days || 0);
  renderOutOfPoolRadar(data.out_of_pool_radar || null);
  renderGroupPills(data.groups_meta || []);
  renderEtfTable(data.etf_details || [], data.groups_meta || []);
}

function renderGroupBlocks(groups) {
  const grid = $("group-blocks-grid");
  if (!groups.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">暂无各宽基买卖明细</div>`;
    return;
  }
  const focused = grid.contains(document.activeElement) ? document.activeElement.dataset.bm : null;
  grid.innerHTML = groups
    .map((g) => {
      const nf = g.net_flow_yi;
      const ntDir = ntIntervalDirection(g.nt_est_low_yi, g.nt_est_high_yi);
      const cardCls =
        nf === null || nf === undefined
          ? "flat"
          : ntDir === "buy" && (g.nt_est_high_yi ?? 0) >= 1.0
          ? "buy"
          : ntDir === "sell" && (g.nt_est_low_yi ?? 0) <= -1.0
          ? "sell"
          : "flat";
      const isCore = g.purity === "核心重仓" || g.purity === "汇金主力";
      const isSelected = g.benchmark_code === state.selectedBenchmark;
      const ntText = fmtShortNtBlock(g.nt_est_low_yi, g.nt_est_high_yi, nf, g.nt_est_mid_yi);
      const ntCls = ntText === "基本未动" ? "text-muted" : ntDirColorClass(ntDir);
      return `
        <div role="button" tabindex="0" aria-pressed="${isSelected}" class="gblock ${cardCls} ${isSelected ? "active-bm" : ""}" data-bm="${escapeHtml(g.benchmark_code || "000300")}" title="点击切换趋势图到 ${escapeHtml(g.group_name)}">
          <div class="gblock-top">
            <div class="gblock-name-wrap">
              <span class="gblock-name">${escapeHtml(g.group_name)}</span>
              ${g.purity ? `<span class="gblock-purity ${isCore ? "core" : ""}">${escapeHtml(g.purity)}</span>` : ""}
            </div>
            <span class="gblock-idx-pct ${flowColorClass(g.index_pct)}">${fmtPct(g.index_pct)}</span>
          </div>
          <div class="gblock-nt-main ${ntCls}">${escapeHtml(ntText)}</div>
          <div class="gblock-meta">
            <span>全池净申赎 <strong class="${flowColorClass(nf)}">${fmtSignedYi(nf, 1)}</strong></span>
            <span>${escapeHtml(g.volume_desc || fmtVolumeDesc(g.avg_amount_ratio))}</span>
          </div>
        </div>
      `;
    })
    .join("");

  grid.querySelectorAll(".gblock").forEach((el) => {
    if (focused && el.dataset.bm === focused) el.focus({ preventScroll: true });
    el.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        if (!event.repeat) el.click();
      }
    };
    el.onclick = () => {
      const bm = el.dataset.bm;
      if (bm) {
        state.selectedBenchmark = bm;
        state.flowScope = bm === "000001" ? "ALL" : "GROUP";
        $("trend-benchmark-select").value = bm;
        syncScopeControls();
        loadDashboard();
      }
    };
  });
}

let renderedDates = [];
function renderDateSelector(dates, activeDate) {
  const sel = $("overview-date-select");
  const valid = dates.filter((d) => typeof d === "string" && /^\d{4}-\d{2}-\d{2}$/.test(d) && getWeekday(d));
  if (!valid.length) {
    sel.replaceChildren(new Option("等待初始化...", ""));
    renderedDates = [];
    return;
  }
  if (valid.length !== renderedDates.length || valid.some((d, i) => d !== renderedDates[i])) {
    const options = document.createDocumentFragment();
    for (const d of valid) options.append(new Option(`${d} (${getWeekday(d)})`, d));
    sel.replaceChildren(options);
    renderedDates = valid;
  }
  sel.value = activeDate || valid[0];
}

function renderHero(latest) {
  renderMainVerdictNotice($("hero-main-verdict-callout"), latest);
  if (!latest) {
    $("hero-card").querySelectorAll('[id$="-callout"]').forEach((el) => el.classList.add("hidden"));
    $("hero-card").querySelectorAll(".metric-value, .metric-sub, .idx-chip strong, #hero-score-num, #hero-date-tag, #hero-stage-pill")
      .forEach((el) => {
        el.textContent = "--";
        el.title = "";
      });
    $("hero-score-ring").style.strokeDashoffset = "289";
    $("hero-verdict-pill").textContent = "首次数据回填中";
    $("hero-verdict-pill").className = "verdict-pill prelim";
    if ($("hero-trispeed-bar")) $("hero-trispeed-bar").classList.add("hidden");
    if ($("hero-evidence-pill")) $("hero-evidence-pill").classList.add("hidden");
    $("hero-summary").textContent = "首次同步完成后自动展示全景视图。如未开始，请点击「立即同步检查」。";
    renderTailBadge(null);
    return;
  }
  const vCls = verdictStyleClass(latest.verdict_code);
  const pill = $("hero-verdict-pill");
  pill.textContent = cleanCopy(latest.verdict_label || "暂无明显异动");
  pill.className = `verdict-pill ${vCls}`;
  const dl = latest.meta?.direction_layer || null;
  const dec = latest.meta?.decision || dl?.decision || null;
  const wr = latest.meta?.wave_regime || dl?.wave_regime || null;

  // v4.5.0 三速独立状态条（近5日主线 / 近10日趋势 / 今日单日）
  const tsBar = $("hero-trispeed-bar");
  if (tsBar) {
    const w5 = wr?.window_5 || latest.meta?.window_5 || null;
    const w10 = wr?.window_10 || latest.meta?.window_10 || null;
    const de = wr?.daily_event || latest.meta?.daily_event || dec?.daily_event || null;
    if (wr && w5 && latest.data_stage === "VERIFIED") {
      tsBar.classList.remove("hidden");
      const c5Tone = w5.direction === "BUY" ? "buy" : w5.direction === "SELL" ? "sell" : (w5.conflict_blocked || w5.rff_conflict ? "warn" : "neutral");
      $("ts-cell-5d").className = `trispeed-cell ${c5Tone}`;
      $("ts-cell-5d").title = `近5日对照覆核 ${w5.rff_valid_days ?? "--"}/5 日`;
      $("ts-5d-cov").textContent = `核实 ${w5.valid_days ?? "--"}/5 日`;
      $("ts-5d-val").textContent = `${cleanCopy(w5.direction_label || "近5日")} ${fmtSignedYi(w5.cum_yi, 1)}`;
      const w5Rng = (w5.cum_low_yi !== undefined && w5.cum_high_yi !== undefined)
        ? `区间 [${fmtSignedYi(w5.cum_low_yi, 1)} ~ ${fmtSignedYi(w5.cum_high_yi, 1)}]`
        : "";
      const w5Span = (w5.start_date && w5.end_date) ? `${w5.start_date.slice(5)}~${w5.end_date.slice(5)}` : "";
      $("ts-5d-sub").textContent = cleanCopy([w5Span, w5Rng, w5.conflict_review_note || ""].filter(Boolean).join(" · "));

      const c10Tone = w10?.direction === "BUY" ? "buy" : w10?.direction === "SELL" ? "sell" : (w10?.conflict_blocked || w10?.rff_conflict ? "warn" : "neutral");
      $("ts-cell-10d").className = `trispeed-cell ${c10Tone}`;
      $("ts-cell-10d").title = w10 ? `近10日对照覆核 ${w10.rff_valid_days ?? "--"}/10 日` : "";
      $("ts-10d-cov").textContent = w10 ? `核实 ${w10.valid_days ?? "--"}/10 日` : "--";
      $("ts-10d-val").textContent = w10 ? `${cleanCopy(w10.direction_label || "近10日")} ${fmtSignedYi(w10.cum_yi, 1)}` : "--";
      $("ts-10d-sub").textContent = cleanCopy(wr.trend_phase_label || (w10?.start_date ? `${w10.start_date.slice(5)}~${w10.end_date.slice(5)}` : "--"));

      const c1Tone = de?.active
        ? (de.is_counter_wave ? "warn" : (de.direction === "BUY" ? "buy" : "sell"))
        : "neutral";
      $("ts-cell-1d").className = `trispeed-cell ${c1Tone}`;
      $("ts-1d-cov").textContent = de?.multiple_ts !== null && de?.multiple_ts !== undefined
        ? `常态 ${Number(de.multiple_ts).toFixed(1)} 倍`
        : "常态";
      $("ts-1d-val").textContent = de?.active ? cleanCopy(de.label || "单日大额异动") : `当日 ${fmtSignedYi(latest.nt_est_mid_yi, 1)}（常态）`;
      $("ts-1d-sub").textContent = de?.active
        ? (de.is_counter_wave ? "与近5日方向相反 · 转向观察" : "单日独立事件触发")
        : `突发门槛 ±${wr.flash_threshold_yi ?? "--"}亿`;
    } else {
      tsBar.classList.add("hidden");
    }
  }
  const evBadge = dec?.evidence_badge || dl?.evidence_badge || latest.meta?.evidence_badge || null;
  const evEl = $("hero-evidence-pill");
  if (evEl) {
    if (evBadge && evBadge.label) {
      evEl.classList.remove("hidden");
      evEl.textContent = cleanCopy(evBadge.label);
      evEl.className = `evidence-pill ${evBadge.tone || "high"}`;
      evEl.title = cleanCopy(evBadge.desc || "当前证据可信度等级");
    } else {
      evEl.classList.add("hidden");
    }
  }

  const sb = stageBadge(latest.data_stage, latest.meta);
  const stEl = $("hero-stage-pill");
  stEl.textContent = sb.text;
  stEl.className = `stage-pill ${sb.cls}`;

  $("hero-date-tag").textContent = `${latest.trade_date} ${getWeekday(latest.trade_date)}`;
  $("hero-summary").textContent = cleanCopy(latest.auto_summary || "");

  // 官方已执行 ETF 事件短窗提示（区分全池印证与仅主题范围公告）
  const offBox = $("hero-official-callout");
  const offEvents = dl?.official_events_active || latest.meta?.official_events_active || [];
  const offScopeStatus = latest.meta?.official_scope_status || dl?.official_scope_status || "";
  if (offBox) {
    if (offEvents.length) {
      offBox.classList.remove("hidden");
      const scopePrefix = offScopeStatus === "scoped_matched" ? "【仅央企主题·不背书全池】" : "";
      $("hero-official-text").textContent =
        scopePrefix +
        offEvents
          .slice(0, 2)
          .map((e) => `[${e.publish_date}] ${e.entity || "官方"}：${e.title}`)
          .join("；");
    } else {
      offBox.classList.add("hidden");
    }
  }

  // 低基数新通道候选参考
  const ncBox = $("hero-new-channel-callout");
  const ncList = dl?.new_channel_candidates || latest.meta?.new_channel_candidates || [];
  if (ncBox) {
    if (ncList.length) {
      ncBox.classList.remove("hidden");
      $("hero-new-channel-text").textContent = ncList
        .slice(0, 2)
        .map((c) => {
          const estTxt =
            c.est_new_channel_yi !== null && c.est_new_channel_yi !== undefined
              ? `估算约 +${Number(c.est_new_channel_yi).toFixed(1)}亿`
              : "成交额为估算值，暂未验证";
          return `${c.group_id} ${c.issuer_count}家基金同步申购 +${Number(c.raw_flow_yi).toFixed(1)}亿 · ${estTxt} · ${cleanCopy(c.trigger_reason)}`;
        })
        .join("；");
    } else {
      ncBox.classList.add("hidden");
    }
  }

  // 信号冲突提示
  const cfBox = $("hero-conflict-callout");
  const cfReasons = dl?.conflict_reasons || [];
  if (cfBox) {
    if (cfReasons.length) {
      cfBox.classList.remove("hidden");
      $("hero-conflict-text").textContent = cleanCopy(cfReasons.join("；"));
    } else {
      cfBox.classList.add("hidden");
    }
  }

  const rotBox = $("hero-rotation-callout");
  if (latest.rotation_desc) {
    rotBox.classList.remove("hidden");
    $("hero-rotation-text").textContent = cleanCopy(latest.rotation_desc);
  } else {
    rotBox.classList.add("hidden");
  }

  // 底牌披露日库存校准修订提示
  const revBox = $("hero-revision-callout");
  const revYi = latest.meta?.inventory_revision_total_yi;
  if (revBox) {
    if (revYi !== null && revYi !== undefined && Math.abs(revYi) >= 0.5) {
      revBox.classList.remove("hidden");
      $("hero-revision-text").textContent = `${revYi > 0 ? "+" : ""}${Number(revYi).toFixed(1)} 亿份（定期报告公布日底牌校准，不计入当日交易）`;
    } else {
      revBox.classList.add("hidden");
    }
  }

  // 历史数据提示
  const baBox = $("hero-broken-anchor-callout");
  if (baBox) {
    if (latest.meta?.cold_start_broken_anchor) {
      baBox.classList.remove("hidden");
      $("hero-broken-anchor-text").textContent = "本地历史数据起点晚于最新实名持仓期，已结合机构持仓上限估算；可在设置页将回填日数设为 1250 补齐历史。";
    } else {
      baBox.classList.add("hidden");
    }
  }

  renderTailBadge(latest.meta?.tail_badge || null);

  const setIdx = (id, pct) => {
    const el = $(id);
    el.textContent = fmtPct(pct);
    el.className = flowColorClass(pct);
  };
  setIdx("idx-sh", latest.sh_index_pct);
  setIdx("idx-hs300", latest.hs300_pct);
  setIdx("idx-zz1000", latest.zz1000_pct);
  setIdx("idx-cyb", latest.cyb_pct);

  const poolEl = $("metric-pool-flow");
  poolEl.textContent = isFiniteNum(latest.total_net_flow_yi) ? fmtSignedYi(latest.total_net_flow_yi, 2) : "待份额披露";
  poolEl.className = `metric-value ${flowColorClass(latest.total_net_flow_yi)}`;
  const compPct = latest.meta?.completeness_pct;
  const qualTxt = isFiniteNum(compPct) ? ` · 覆盖 ${compPct}%` : "";
  const hasSplitFlow = isFiniteNum(latest.gross_inflow_yi) && isFiniteNum(latest.gross_outflow_yi);
  $("metric-pool-split").textContent = hasSplitFlow
    ? `宽基流入 +${Number(latest.gross_inflow_yi).toFixed(1)}亿 ｜ 流出 -${Number(latest.gross_outflow_yi).toFixed(1)}亿${qualTxt}`
    : "交易所每日盘后更新份额后自动计算";

  const ntEl = $("metric-nt-range");
  const ntDir = ntIntervalDirection(latest.nt_est_low_yi, latest.nt_est_high_yi, latest.verdict_code);
  if (isFiniteNum(latest.nt_est_mid_yi)) {
    ntEl.textContent =
      latest.verdict_code === "UNCERTAIN"
        ? `情景分歧 ${fmtSignedYi(latest.nt_est_mid_yi, 1)}`
        : fmtSignedYi(latest.nt_est_mid_yi, 1);
  } else {
    ntEl.textContent = fmtNtRange(latest.nt_est_low_yi, latest.nt_est_high_yi, latest.verdict_code);
  }
  const midColorCls =
    latest.verdict_code === "UNCERTAIN"
      ? "text-muted"
      : ntDir !== "flat"
      ? ntDirColorClass(ntDir)
      : flowColorClass(latest.nt_est_mid_yi);
  ntEl.className = `metric-value ${midColorCls}`;

  // 双时钟信息（精简显示主区间 + 实名期，详细锚龄移至悬停提示）
  const namedRd = latest.meta?.named_anchor_report_date || latest.meta?.anchor_report_date;
  const namedAge = latest.meta?.named_anchor_age_days ?? latest.meta?.anchor_age_days;
  const structRd = latest.meta?.struct_anchor_report_date;
  const structAge = latest.meta?.struct_anchor_age_days;
  const clockParts = [];
  if (namedRd) clockParts.push(`实名持仓 ${namedRd}${namedAge !== null && namedAge !== undefined ? `（距今 ${namedAge} 天）` : ""}`);
  if (structRd) clockParts.push(`机构持仓 ${structRd}${structAge !== null && structAge !== undefined ? `（距今 ${structAge} 天）` : ""}`);
  const rngTxt =
    isFiniteNum(latest.nt_est_low_yi) && isFiniteNum(latest.nt_est_high_yi)
      ? `区间 ${Number(latest.nt_est_low_yi) >= 0 ? "+" : ""}${Number(latest.nt_est_low_yi).toFixed(1)} ~ ${Number(latest.nt_est_high_yi) >= 0 ? "+" : ""}${Number(latest.nt_est_high_yi).toFixed(1)}亿`
      : "等待盘后份额披露";
  const anchorShort = namedRd ? ` · 实名底牌 ${namedRd}` : "";
  $("metric-nt-mid").textContent = `${rngTxt}${anchorShort}`;
  $("metric-nt-mid").title = clockParts.join(" ｜ ");

  const score = Math.round(latest.nt_confidence || 0);
  $("hero-score-num").textContent = score;
  const ring = $("hero-score-ring");
  const circumference = 2 * Math.PI * 46;
  ring.style.strokeDasharray = String(circumference);
  ring.style.strokeDashoffset = String(circumference * (1 - score / 100));
  ring.style.stroke =
    vCls === "buy"
      ? "#DC2626"
      : vCls === "sell"
      ? "#16A34A"
      : vCls === "rotation"
      ? "#2563EB"
      : vCls === "candidate"
      ? "#7C3AED"
      : vCls === "conflict" || vCls === "prelim"
      ? "#D97706"
      : "#64748B";
}

function renderOutOfPoolRadar(radarData) {
  const card = $("out-of-pool-radar-card");
  const list = $("out-of-pool-radar-list");
  if (!card || !list) return;
  const items = radarData?.items || [];
  if (!items.length) {
    card.classList.add("hidden");
    list.innerHTML = "";
    return;
  }
  card.classList.remove("hidden");
  if ($("out-of-pool-radar-desc") && radarData.trade_date) {
    $("out-of-pool-radar-desc").textContent = `截至 ${radarData.trade_date} 池外宽基 ETF 出现明显份额变动，仅作趋势观察参考，不计入国家队估算`;
  }
  list.innerHTML = items
    .map((m) => {
      const dSh = m.delta_shares_yi;
      const cls = dSh > 0 ? "buy" : dSh < 0 ? "sell" : "";
      const relTxt = m.rel_pct !== null && m.rel_pct !== undefined ? ` (${m.rel_pct > 0 ? "+" : ""}${Number(m.rel_pct).toFixed(1)}%)` : "";
      const dTxt = dSh !== null && dSh !== undefined ? `${dSh > 0 ? "+" : ""}${Number(dSh).toFixed(2)}亿份` : "--";
      return `<span class="radar-chip ${cls}" title="总份额 ${escapeHtml(m.total_shares_yi ?? "--")}亿份 · ${escapeHtml(m.exchange || "")}">${escapeHtml(m.code)} ${escapeHtml(m.name || "")} <strong>${escapeHtml(dTxt)}</strong>${escapeHtml(relTxt)}</span>`;
    })
    .join("");
}

function renderTailBadge(tailBadge) {
  const el = $("tail-badge-pill");
  if (!el) return;
  if (!tailBadge || !tailBadge.available) {
    el.classList.add("hidden");
    el.classList.remove("active");
    el.textContent = "";
    return;
  }
  el.classList.remove("hidden");
  el.classList.toggle("active", !!tailBadge.active);
  el.textContent = (tailBadge.active ? "⚡ " : "⏱ ") + cleanCopy(tailBadge.label || "主力尾盘");
  el.title = cleanCopy(tailBadge.detail || "12只核心池尾盘30分钟成交参考（不计入主评分）");
}

function renderWindowStats(ws, asOfDate = null) {
  const map = [
    ["d20", "ws-20"],
    ["d60", "ws-60"],
    ["d250", "ws-250"],
    ["d1250", "ws-1250"],
  ];
  const cutoffNote = asOfDate && state.selectedDate ? ` · 截${asOfDate.slice(5)}` : "";
  for (const [k, prefix] of map) {
    const item = ws?.[k];
    const valEl = $(`${prefix}-net`);
    if (!valEl) continue;
    if (!item) {
      valEl.className = "stat-val";
      valEl.textContent = "--";
      $(`${prefix}-sub`).textContent = "暂无数据";
      continue;
    }
    valEl.textContent = fmtSignedYi(item.nt_mid_yi, 1);
    valEl.className = `stat-val ${flowColorClass(item.nt_mid_yi)}`;
    $(`${prefix}-sub`).textContent = `全池 ${fmtSignedYi(item.net_flow_yi, 1)} · 买${item.buy_days}/卖${item.sell_days}/调${item.rotation_days}天${cutoffNote}`;
  }
}

function renderLamps(lamps) {
  const grid = $("lamps-grid");
  if (!lamps.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;">暂无信号灯数据</div>`;
    return;
  }
  grid.innerHTML = lamps
    .map((l) => {
      const wt = LAMP_WEIGHT_LABELS[l.id] || "";
      return `
      <div class="lamp-card ${escapeHtml(l.state)}">
        <div class="lamp-top">
          <div class="lamp-name"><span class="lamp-dot ${escapeHtml(l.state)}"></span>${escapeHtml(cleanCopy(l.name))}${wt ? ` <span class="lamp-weight-tag">${wt}</span>` : ""}</div>
          <span class="lamp-score">${l.state === "na" ? "--" : Math.round(l.score) + "分"}</span>
        </div>
        <div class="lamp-val">${escapeHtml(cleanCopy(l.value_text))}</div>
        <div class="lamp-extra">
          <div class="lamp-thresh">阈值：${escapeHtml(cleanCopy(l.threshold_text))}</div>
          <div class="lamp-detail">${escapeHtml(cleanCopy(l.detail))}</div>
        </div>
      </div>
    `;
    })
    .join("");
}

function renderTrendChart(...args) {
  if (!args[0].length) $("trend-chart-title").textContent = "资金走势";
  drawChart("trend", args[0], "暂无可绘制的趋势数据", () => paintTrendChart(...args));
}

function paintTrendChart(trend, bmSelected, flowScope, groupsMeta, missingFlowDays) {
  const dom = $("chart-trend");
  if (!state.charts.trend) {
    state.charts.trend = echarts.init(dom);
    state.charts.trend.on("click", (params) => {
      if (params && renderedDates.includes(params.name)) {
        state.selectedDate = params.name;
        loadDashboard();
      }
    });
  }
  const isNt = state.flowMetric === "NT";
  const bmName = bmSelected?.name || "沪深300";
  const isGroup = flowScope === "GROUP" && bmSelected?.group && bmSelected.group !== "SOE";
  const grpMatch = (groupsMeta || []).find((g) => g.id === bmSelected?.group);
  const scopePrefix = isGroup ? (grpMatch?.name || bmName) : "全宽基";
  const metricLabel = isNt ? "国家队估算买卖" : "全池净申赎";
  const barTitle = `${scopePrefix}${metricLabel}(亿)`;
  const cumTitle = isNt ? `${scopePrefix}累计国家队估算(亿)` : `${scopePrefix}累计净申赎(亿)`;
  $("trend-chart-title").textContent = `${scopePrefix}${metricLabel} vs ${bmName}`;

  const showCum = $("toggle-cum-line").checked;
  const dates = trend.map((x) => x.trade_date);
  const flows = trend.map((x) => {
    const raw = isNt ? x.nt_est_mid_yi : x.total_net_flow_yi;
    if (raw === null || raw === undefined) return null;
    return {
      value: raw,
      itemStyle: {
        color: raw >= 0 ? "#EF4444" : "#22C55E",
        borderRadius: raw >= 0 ? [3, 3, 0, 0] : [0, 0, 3, 3],
      },
    };
  });
  // 禁止跨指数代填：缺失基准点位时保留 null 断线
  const bmLine = trend.map((x) => (x.benchmark_close !== null && x.benchmark_close !== undefined ? x.benchmark_close : null));
  const cumLine = trend.map((x) => (isNt ? x.cum_nt_mid_yi : x.cum_flow_yi));

  const series = [
    {
      name: barTitle,
      type: "bar",
      data: flows,
      barMaxWidth: 16,
      yAxisIndex: 0,
      itemStyle: { color: "#EF4444" },
    },
    {
      name: `${bmName}走势`,
      type: "line",
      data: bmLine,
      yAxisIndex: 1,
      showSymbol: false,
      connectNulls: false,
      smooth: true,
      lineStyle: { color: "#1E293B", width: 2 },
      itemStyle: { color: "#1E293B" },
    },
  ];
  if (showCum) {
    series.push({
      name: cumTitle,
      type: "line",
      data: cumLine,
      yAxisIndex: 0,
      showSymbol: false,
      smooth: true,
      lineStyle: { color: "#2563EB", width: 2, type: "dashed" },
      itemStyle: { color: "#2563EB" },
    });
  }

  state.charts.trend.setOption(
    {
      animation: trend.length <= 250 && !matchMedia("(prefers-reduced-motion: reduce)").matches,
      tooltip: {
        confine: true,
        trigger: "axis",
        backgroundColor: "rgba(255,255,255,0.97)",
        borderColor: "#E2E8F0",
        textStyle: { color: "#0F172A", fontSize: 12 },
        formatter: (params) => {
          const idx = params[0]?.dataIndex;
          const row = trend[idx];
          if (!row) return "";
          const nf = row.total_net_flow_yi !== null && row.total_net_flow_yi !== undefined ? fmtSignedYi(row.total_net_flow_yi, 2) : "待披露";
          const nt = fmtNtRange(row.nt_est_low_yi, row.nt_est_high_yi);
          const ntMid = row.nt_est_mid_yi !== null && row.nt_est_mid_yi !== undefined ? fmtSignedYi(row.nt_est_mid_yi, 1) : "--";
          const bClose = row.benchmark_close !== null && row.benchmark_close !== undefined ? row.benchmark_close : "当日缺失";
          const bPct = row.benchmark_pct !== null && row.benchmark_pct !== undefined ? ` (${fmtPct(row.benchmark_pct)})` : "";
          const missHint = missingFlowDays > 0 ? ` <span style="color:#94A3B8;">(区间缺${escapeHtml(missingFlowDays)}日)</span>` : "";
          return `
            <div style="font-weight:700;margin-bottom:4px;">${escapeHtml(row.trade_date)} · ${escapeHtml(cleanCopy(row.verdict_label || ""))}</div>
            <div>${escapeHtml(scopePrefix)}国家队估算：<b>${escapeHtml(nt)}</b>（中值 ${escapeHtml(ntMid)}）</div>
            <div>${escapeHtml(scopePrefix)}全池净申赎：<b>${escapeHtml(nf)}</b></div>
            <div>${escapeHtml(bmName)}：<b>${escapeHtml(String(bClose))}</b>${escapeHtml(bPct)}</div>
            <div>${escapeHtml(cumTitle)}：<b>${escapeHtml(fmtSignedYi(isNt ? row.cum_nt_mid_yi : row.cum_flow_yi, 1))}</b>${missHint}</div>
          `;
        },
      },
      legend: {
        top: 2,
        left: "center",
        itemGap: 18,
        textStyle: { fontSize: 12, color: "#475569" },
      },
      dataZoom: [
        { type: "inside", xAxisIndex: 0, filterMode: "filter" },
        {
          type: "slider",
          xAxisIndex: 0,
          filterMode: "filter",
          height: 22,
          bottom: 4,
          borderColor: "#E2E8F0",
          fillerColor: "rgba(37,99,235,0.12)",
          handleStyle: { color: "#2563EB" },
          textStyle: { color: "#64748B", fontSize: 10 },
        },
      ],
      grid: { left: 56, right: 62, top: 48, bottom: 54 },
      xAxis: {
        type: "category",
        data: dates,
        axisLine: { lineStyle: { color: "#CBD5E1" } },
        axisLabel: { color: "#64748B", fontSize: 11 },
      },
      yAxis: [
        {
          type: "value",
          name: isNt ? "国家队估算(亿)" : "净申赎(亿)",
          nameGap: 14,
          nameTextStyle: { color: "#8A94A6", fontSize: 11, align: "left" },
          splitLine: { lineStyle: { color: "#F1F5F9" } },
          axisLabel: { color: "#64748B", fontSize: 11 },
        },
        {
          type: "value",
          scale: true,
          name: "",
          splitLine: { show: false },
          axisLabel: { color: "#64748B", fontSize: 11 },
        },
      ],
      series,
    },
    true
  );
}

function renderGroupPills(groupsMeta) {
  const wrap = $("etf-group-pills");
  const list = [{ id: "ALL", name: "全部" }, ...groupsMeta];
  wrap.innerHTML = list
    .map(
      (g) => `<button class="pill ${state.selectedGroupFilter === g.id ? "active" : ""}" aria-pressed="${state.selectedGroupFilter === g.id}" data-gid="${escapeHtml(g.id)}">${escapeHtml(g.name)}</button>`
    )
    .join("");
  wrap.querySelectorAll(".pill").forEach((btn) => {
    btn.onclick = () => {
      state.selectedGroupFilter = btn.dataset.gid;
      wrap.querySelectorAll(".pill").forEach(item => {
        item.classList.toggle("active", item === btn);
        item.setAttribute("aria-pressed", String(item === btn));
      });
      renderEtfTable(state.dashboardData?.etf_details || [], groupsMeta);
    };
  });
}

function renderEtfTable(rows, groupsMeta) {
  const tbody = $("etf-table-body");
  const gMap = Object.fromEntries(groupsMeta.map((g) => [g.id, g.name]));
  const filtered =
    state.selectedGroupFilter === "ALL"
      ? rows
      : rows.filter((r) => r.group_id === state.selectedGroupFilter);

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="11" class="empty-state">暂无当日 ETF 明细数据</td></tr>`;
    return;
  }

  tbody.innerHTML = filtered
    .map((r) => {
      const amtYi = r.amount ? (r.amount / 1e8).toFixed(2) + (r.amount_is_estimated ? "*" : "") : "--";
      const amtTip = r.amount_is_estimated ? "估算成交额" : "真实交易所成交额";
      const sharesYi = r.total_shares ? (r.total_shares / 1e8).toFixed(2) : "--";
      const deltaYi =
        r.flow_status === "split"
          ? "折算过滤"
          : r.share_delta !== null && r.share_delta !== undefined
          ? `${r.share_delta > 0 ? "+" : ""}${(r.share_delta / 1e8).toFixed(2)}${r.flow_status === "split_adjusted" ? " (折)" : ""}`
          : "--";
      const flowTxt = r.flow_status === "split" ? "折算过滤" : fmtSignedYi(r.net_flow_yi, 2);
      const ntDfTxt = r.nt_dF_yi !== null && r.nt_dF_yi !== undefined ? fmtSignedYi(r.nt_dF_yi, 2) : "--";
      const effTxt = r.eff_ratio !== null && r.eff_ratio !== undefined ? `${(r.eff_ratio * 100).toFixed(1)}%` : "--";
      const effCls = r.eff_ratio >= 0.50 ? "text-red" : r.eff_ratio >= 0.38 ? "text-blue" : "";
      const ratioTxt = fmtVolumeDesc(r.amount_ratio);
      const ratioTip = r.amount_ratio ? `当日成交额约为近20日中位数的 ${Number(r.amount_ratio).toFixed(2)} 倍` : "";
      const ratioCls = r.amount_ratio >= 1.8 ? "text-red" : r.amount_ratio >= 1.35 ? "text-blue" : "";
      return `
        <tr>
          <td class="code-cell">${escapeHtml(r.code)}<span class="code-sub">${escapeHtml(r.name || "")}</span></td>
          <td><span class="group-chip">${escapeHtml(gMap[r.group_id] || r.group_id || "")}</span></td>
          <td class="col-extra num">${r.close ? Number(r.close).toFixed(3) : "--"}</td>
          <td class="num ${flowColorClass(r.pct_chg)}">${fmtPct(r.pct_chg)}</td>
          <td class="num" title="${amtTip}">${amtYi}</td>
          <td class="num ${ratioCls}" title="${ratioTip}">${escapeHtml(ratioTxt)}</td>
          <td class="col-extra num ${effCls}" title="申赎金额占成交额比例">${effTxt}</td>
          <td class="col-extra num">${sharesYi}</td>
          <td class="col-extra num ${flowColorClass(r.share_delta)}">${deltaYi}</td>
          <td class="num ${flowColorClass(r.net_flow_yi)}">${flowTxt}</td>
          <td class="num ${flowColorClass(r.nt_dF_yi)}">${ntDfTxt}</td>
        </tr>
      `;
    })
    .join("");
}

/* 所有同步入口共享同一把提交锁。 */
async function triggerSync(force = false) {
  if (syncPending || state.wasRunning) return;
  syncPending = true;
  pausePolling();
  updateSyncButtons();
  try {
    const res = await apiSend("/api/sync", "POST", { force });
    // 有些同步会在下一次轮询前结束，收到已启动确认即跟踪完成事件。
    if (res.started) state.wasRunning = true;
    showToast(res.message);
  } catch (e) {
    showToast("触发同步失败：" + e.message);
  } finally {
    syncPending = false;
    updateSyncButtons();
    pollStatus(true);
  }
}

/* ==================== 事件绑定 ==================== */
function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.onclick = () => switchView(btn.dataset.view);
  });

  $("btn-sync-now").onclick = () => triggerSync(false);
  $("btn-force-resync").onclick = () => triggerSync(true);
  $("btn-refresh-holdings").onclick = () => triggerSync(true);
  if ($("btn-health-resync")) $("btn-health-resync").onclick = () => triggerSync(true);

  $("overview-date-select").onchange = (e) => {
    state.selectedDate = e.target.value || null;
    loadDashboard();
  };

  $("trend-benchmark-select").onchange = (e) => {
    state.selectedBenchmark = e.target.value || "000300";
    syncScopeControls();
    loadDashboard();
  };

  $("trend-metric-tabs").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.onclick = () => {
      state.flowMetric = btn.dataset.metric;
      $("trend-metric-tabs").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      if (state.dashboardData) {
        renderTrendChart(
          state.dashboardData.trend || [],
          state.dashboardData.benchmark_selected,
          state.dashboardData.flow_scope,
          state.dashboardData.groups_meta || [],
          state.dashboardData.missing_flow_days || 0
        );
      }
    };
  });

  if ($("btn-toggle-lamps")) {
    $("btn-toggle-lamps").onclick = () => {
      const grid = $("lamps-grid");
      if (!grid) return;
      const expanded = grid.classList.toggle("expanded");
      $("btn-toggle-lamps").setAttribute("aria-expanded", String(expanded));
      $("btn-toggle-lamps").textContent = expanded ? "收起信号拆解" : "查看信号拆解";
    };
  }

  if ($("btn-toggle-etf-cols")) {
    $("btn-toggle-etf-cols").onclick = () => {
      const tbl = $("etf-detail-table");
      if (!tbl) return;
      const showAll = tbl.classList.toggle("show-all-cols");
      $("btn-toggle-etf-cols").setAttribute("aria-expanded", String(showAll));
      $("btn-toggle-etf-cols").textContent = showAll ? "收起次要列" : "展开全部列";
    };
  }

  $("trend-scope-tabs").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.onclick = () => {
      if (btn.disabled) return;
      state.flowScope = btn.dataset.scope;
      syncScopeControls();
      loadDashboard();
    };
  });

  $("trend-range-tabs").querySelectorAll(".seg-btn").forEach((btn) => {
    btn.onclick = () => {
      state.trendDays = Number(btn.dataset.days);
      $("trend-range-tabs").querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      loadDashboard();
    };
  });

  $("toggle-cum-line").onchange = () => {
    if (state.dashboardData) {
      renderTrendChart(
        state.dashboardData.trend || [],
        state.dashboardData.benchmark_selected,
        state.dashboardData.flow_scope,
        state.dashboardData.groups_meta || [],
        state.dashboardData.missing_flow_days || 0
      );
    }
  };

  // 日志筛选与分页加载
  $("journal-verdict-pills").querySelectorAll(".pill").forEach((btn) => {
    btn.onclick = () => {
      state.journalVerdict = btn.dataset.verdict;
      $("journal-verdict-pills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b === btn));
      loadJournal(false);
    };
  });
  ["journal-start-date", "journal-end-date", "journal-only-notes"].forEach((id) => {
    $(id).onchange = () => loadJournal(false);
  });
  function handleCard(event) {
    const card = event.target.closest(".journal-card");
    if (card && (event.type === "click" || event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      openLogDrawer(card.dataset.date);
    }
  }
  $("journal-list").addEventListener("click", handleCard);
  $("journal-list").addEventListener("keydown", handleCard);
  $("journal-keyword").oninput = () => {
    journalRequests.cancel();
    $("btn-journal-load-more").disabled = true;
    clearTimeout(journalTimer);
    journalTimer = setTimeout(() => loadJournal(false), 250);
  };
  if ($("btn-journal-load-more")) {
    $("btn-journal-load-more").onclick = () => {
      $("btn-journal-load-more").disabled = true;
      loadJournal(true);
    };
  }

  $("btn-export-md").onclick = () => {
    const q = buildJournalQueryParams();
    q.set("fmt", "markdown");
    window.open(`/api/logs/export?${q.toString()}`, "_blank", "noopener");
  };
  $("btn-export-csv").onclick = () => {
    const q = buildJournalQueryParams();
    q.set("fmt", "csv");
    window.open(`/api/logs/export?${q.toString()}`, "_blank", "noopener");
  };

  // 抽屉
  $("btn-close-drawer").onclick = closeLogDrawer;
  document.addEventListener("keydown", dialogKey);
  $("drawer-backdrop").onclick = closeLogDrawer;
  $("btn-save-note").onclick = saveDrawerNote;
  $("drawer-quick-tags").querySelectorAll(".qtag").forEach((btn) => {
    btn.onclick = () => {
      const inp = $("drawer-tags-input");
      const existing = inp.value
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const tag = btn.dataset.tag;
      if (!existing.includes(tag)) existing.push(tag);
      inp.value = existing.join(", ");
    };
  });

  // 口径说明弹窗
  $("btn-open-methodology").onclick = () => {
    drawerRequests.cancel();
    showDialog("method-modal", "btn-close-method");
  };
  $("btn-close-method").onclick = () => hideDialog("method-modal");
  $("method-modal").onclick = (e) => {
    if (e.target === $("method-modal")) hideDialog("method-modal");
  };

  $("ann-list").addEventListener("click", event => {
    if (event.target.closest('a[aria-disabled="true"]')) event.preventDefault();
  });

  // 设置与测试推送
  $("view-settings").addEventListener("input", editSettings);
  document.querySelectorAll("#view-settings input[type=password]").forEach((input) => {
    input.addEventListener("focus", () => {
      if (input.value === "********") input.select();
    });
  });
  $("set-auto-calibrate").onchange = () => {
    $("set-alert-flow").disabled = $("set-auto-calibrate").checked;
    syncScaleBsControls();
  };
  if ($("set-scale-bs-tabs")) {
    $("set-scale-bs-tabs").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.onclick = () => {
        if (btn.disabled) return;
        editSettings();
        state.scaleBsPct = Number(btn.dataset.bs) || 0.65;
        syncScaleBsControls();
      };
    });
  }
  $("btn-save-settings").onclick = saveSettings;
  document.querySelectorAll("[data-test-channel]").forEach((btn) => {
    btn.onclick = async () => {
      if (!settingsReady || btn.disabled) return;
      const ch = btn.dataset.testChannel;
      btn.disabled = true;
      try {
        const res = await apiSend("/api/settings/test-notify", "POST", {
          channel: ch,
          settings_override: readSettingsForm(),
        });
        showToast(res.ok ? `测试发送成功 (${ch})` : `发送失败：${res.message}`, 3500);
      } catch (e) {
        showToast(`发送失败：${e.message}`, 4000);
      } finally {
        btn.disabled = false;
      }
    };
  });

  bindLifecycle();
}

window.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  loadDashboard();
  pollStatus();
});
