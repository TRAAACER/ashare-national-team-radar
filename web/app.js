/* 国家队动向监控 (GJDJK) 前端交互逻辑 v4.5.0 */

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

let dashboardReqSeq = 0;
let dashboardAbort = null;
let journalReqSeq = 0;
let journalAbort = null;
let drawerReqSeq = 0;
let drawerAbort = null;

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
  if (/^https?:\/\//i.test(s)) return s;
  return "#";
}

function isFiniteNum(v) {
  return v !== null && v !== undefined && v !== "" && Number.isFinite(Number(v));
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

async function apiGet(url, options = {}) {
  const r = await fetch(url, options);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  return r.json();
}

async function apiSend(url, method, body) {
  const r = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const data = await r.json();
  if (!r.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map((x) => x.msg || JSON.stringify(x)).join("；")
      : data.message || data.detail || `HTTP ${r.status}`;
    throw new Error(detail);
  }
  return data;
}

function fmtSignedYi(val, digits = 1) {
  if (val === null || val === undefined || Number.isNaN(val)) return "--";
  const sign = val > 0 ? "+" : "";
  return `${sign}${Number(val).toFixed(digits)}亿`;
}

function fmtPct(val) {
  if (val === null || val === undefined) return "--";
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
  if (low === null || high === null || low === undefined || high === undefined) {
    return "份额待披露";
  }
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
  if (low === null || high === null || low === undefined || high === undefined) {
    return Math.abs(netFlow) < 1.0 ? "基本未动" : fmtSignedYi(netFlow, 1);
  }
  const dir = ntIntervalDirection(low, high);
  const hasMid = mid !== null && mid !== undefined && !Number.isNaN(Number(mid));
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
  if (ratio === null || ratio === undefined || Number.isNaN(ratio)) return "--";
  if (ratio >= 2.2) return `巨量(${ratio.toFixed(1)}倍)`;
  if (ratio >= 1.25) return `放量 +${Math.round((ratio - 1) * 100)}%`;
  if (ratio >= 0.8) return "量能常态";
  return `缩量 -${Math.round((1 - ratio) * 100)}%`;
}

function getWeekday(dateStr) {
  const dt = new Date(dateStr + "T00:00:00");
  return Number.isNaN(dt.getTime()) ? "" : WEEKDAYS[dt.getDay()];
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
  state.currentView = viewName;
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((sec) => {
    sec.classList.toggle("active", sec.id === `view-${viewName}`);
  });

  if (viewName === "overview") {
    loadDashboard();
    setTimeout(() => Object.values(state.charts).forEach((c) => c && c.resize()), 60);
  } else if (viewName === "journal") {
    loadJournal();
  } else if (viewName === "holdings") {
    loadHoldingsAndAnnouncements();
  } else if (viewName === "settings") {
    loadSettings();
  }
}

/* ==================== 后台同步状态轮询 ==================== */
async function pollStatus() {
  try {
    const st = await apiGet("/api/status");
    const dot = $("sidebar-status-dot");
    const txt = $("sidebar-status-text");
    const banner = $("sync-banner");
    const btnSync = $("btn-sync-now");

    $("nav-log-count").textContent = st.total_logs ?? 0;
    $("sidebar-latest-date").textContent = `最新交易日：${st.latest_trade_date || "尚无数据"}`;
    const ai = st.autostart_info || {};
    $("sidebar-autostart").textContent = ai.enabled
      ? `定时巡检：周一至五 ${ai.schedule_time || "22:30"}`
      : "定时巡检：未开启";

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
      $("sync-banner-pct").textContent = `${st.progress || 0}%`;
      $("sync-progress-fill").style.width = `${st.progress || 0}%`;
      btnSync.disabled = true;
      state.wasRunning = true;
    } else {
      banner.classList.add("hidden");
      btnSync.disabled = false;
      if (st.last_error || errIssues.length) {
        dot.className = "status-dot error";
        txt.textContent = errIssues.length ? "数据源异常预警" : "上次同步异常";
      } else {
        dot.className = "status-dot";
        txt.textContent = "本地已同步";
      }
      if (state.wasRunning) {
        state.wasRunning = false;
        showToast(st.message || "同步更新完成");
        if (state.currentView === "overview") loadDashboard();
        if (state.currentView === "journal") loadJournal();
        if (state.currentView === "holdings") loadHoldingsAndAnnouncements();
      }
    }
  } catch (e) {
    console.warn("status poll failed", e);
  }
}

/* ==================== 视图 1：今日全景 ==================== */
async function loadDashboard() {
  const seq = ++dashboardReqSeq;
  if (dashboardAbort) {
    try {
      dashboardAbort.abort();
    } catch (_) {}
  }
  dashboardAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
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
      dashboardAbort ? { signal: dashboardAbort.signal } : {}
    );
    if (seq !== dashboardReqSeq) return;
    state.dashboardData = data;
    if (data.flow_scope && data.flow_scope !== state.flowScope) {
      state.flowScope = data.flow_scope;
      syncScopeControls();
    }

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
    // 图表独立容错，避免图表组件异常阻断下方 ETF 明细表渲染
    try {
      renderTrendChart(data.trend || [], data.benchmark_selected, data.flow_scope, data.groups_meta || [], data.missing_flow_days || 0);
    } catch (ce) {
      console.error("Trend chart render error:", ce);
    }
    renderOutOfPoolRadar(data.out_of_pool_radar || null);
    renderGroupPills(data.groups_meta || []);
    renderEtfTable(data.etf_details || [], data.groups_meta || []);
  } catch (e) {
    if (e?.name === "AbortError" || seq !== dashboardReqSeq) return;
    console.error(e);
    showToast("加载看板失败：" + e.message);
  }
}

function renderGroupBlocks(groups) {
  const grid = $("group-blocks-grid");
  if (!groups.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:span 4;">暂无各宽基买卖明细</div>`;
    return;
  }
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
        <div class="gblock ${cardCls} ${isSelected ? "active-bm" : ""}" data-bm="${escapeHtml(g.benchmark_code || "000300")}" title="点击切换趋势图到 ${escapeHtml(g.group_name)}">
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

function renderDateSelector(dates, activeDate) {
  const sel = $("overview-date-select");
  if (!dates.length) {
    sel.innerHTML = `<option value="">等待初始化...</option>`;
    return;
  }
  sel.innerHTML = dates
    .map((d) => `<option value="${d}" ${d === activeDate ? "selected" : ""}>${d} (${getWeekday(d)})</option>`)
    .join("");
}

function renderHero(latest) {
  if (!latest) {
    $("hero-verdict-pill").textContent = "首次数据回填中";
    $("hero-verdict-pill").className = "verdict-pill prelim";
    if ($("hero-trispeed-bar")) $("hero-trispeed-bar").classList.add("hidden");
    if ($("hero-evidence-pill")) $("hero-evidence-pill").classList.add("hidden");
    $("hero-summary").textContent = "系统正在拉取近 5 年宽基 ETF 行情、净值与交易所份额，完成后将自动展示全景视图。";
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

  // 官方已执行 ETF 事件短窗提示
  const offBox = $("hero-official-callout");
  const offEvents = dl?.official_events_active || latest.meta?.official_events_active || [];
  if (offBox) {
    if (offEvents.length) {
      offBox.classList.remove("hidden");
      $("hero-official-text").textContent = offEvents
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
      return `<span class="radar-chip ${cls}" title="总份额 ${m.total_shares_yi ?? "--"}亿份 · ${escapeHtml(m.exchange || "")}">${escapeHtml(m.code)} ${escapeHtml(m.name || "")} <strong>${escapeHtml(dTxt)}</strong>${escapeHtml(relTxt)}</span>`;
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
  if (!ws) return;
  const map = [
    ["d20", "ws-20"],
    ["d60", "ws-60"],
    ["d250", "ws-250"],
    ["d1250", "ws-1250"],
  ];
  const cutoffNote = asOfDate && state.selectedDate ? ` · 截${asOfDate.slice(5)}` : "";
  for (const [k, prefix] of map) {
    const item = ws[k];
    const valEl = $(`${prefix}-net`);
    if (!item || !valEl) continue;
    valEl.textContent = fmtSignedYi(item.nt_mid_yi, 1);
    valEl.className = `stat-val ${flowColorClass(item.nt_mid_yi)}`;
    $(`${prefix}-sub`).textContent = `全池 ${fmtSignedYi(item.net_flow_yi, 1)} · 买${item.buy_days}/卖${item.sell_days}/调${item.rotation_days}天${cutoffNote}`;
  }
}

function renderLamps(lamps) {
  const grid = $("lamps-grid");
  if (!lamps.length) {
    grid.innerHTML = `<div class="empty-state" style="grid-column:span 5;">暂无信号灯数据</div>`;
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

function renderTrendChart(trend, bmSelected, flowScope, groupsMeta, missingFlowDays) {
  const dom = $("chart-trend");
  if (typeof echarts === "undefined") {
    dom.innerHTML = `<div class="empty-state">图表组件未加载（请检查 /static/vendor/echarts.min.js）</div>`;
    return;
  }
  if (!state.charts.trend) {
    state.charts.trend = echarts.init(dom);
    state.charts.trend.on("click", (params) => {
      if (params && params.name) {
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
      tooltip: {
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
          const missHint = missingFlowDays > 0 ? ` <span style="color:#94A3B8;">(区间缺${missingFlowDays}日)</span>` : "";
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
      (g) => `<button class="pill ${state.selectedGroupFilter === g.id ? "active" : ""}" data-gid="${escapeHtml(g.id)}">${escapeHtml(g.name)}</button>`
    )
    .join("");
  wrap.querySelectorAll(".pill").forEach((btn) => {
    btn.onclick = () => {
      state.selectedGroupFilter = btn.dataset.gid;
      renderGroupPills(groupsMeta);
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

/* ==================== 视图 2：每日历史日志 ==================== */
function buildJournalQueryParams() {
  const q = new URLSearchParams({ verdict: state.journalVerdict });
  const sd = $("journal-start-date").value;
  const ed = $("journal-end-date").value;
  const kw = $("journal-keyword").value.trim();
  const onlyNote = $("journal-only-notes").checked;
  if (sd) q.set("start_date", sd);
  if (ed) q.set("end_date", ed);
  if (kw) q.set("keyword", kw);
  if (onlyNote) q.set("only_with_note", "true");
  return q;
}

async function loadJournal(append = false) {
  const seq = ++journalReqSeq;
  if (journalAbort) {
    try {
      journalAbort.abort();
    } catch (_) {}
  }
  journalAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
  try {
    const isAppend = append === true;
    const reqOffset = isAppend ? state.journalOffset : 0;
    const q = buildJournalQueryParams();
    q.set("limit", String(state.journalPageSize));
    q.set("offset", String(reqOffset));
    const res = await apiGet(
      `/api/logs?${q.toString()}`,
      journalAbort ? { signal: journalAbort.signal } : {}
    );
    if (seq !== journalReqSeq) return;
    const batch = res.items || [];
    state.journalTotal = Number(res.total ?? batch.length);
    if (isAppend) {
      const seen = new Set(state.journalItems.map((x) => x.trade_date));
      for (const it of batch) {
        if (!seen.has(it.trade_date)) state.journalItems.push(it);
      }
    } else {
      state.journalItems = batch;
    }
    state.journalOffset = state.journalItems.length;
    const hasMore = Boolean(res.has_more) && state.journalItems.length < state.journalTotal;
    renderJournalList(state.journalItems, state.journalTotal, hasMore);
  } catch (e) {
    if (e?.name === "AbortError" || seq !== journalReqSeq) return;
    if ($("btn-journal-load-more")) $("btn-journal-load-more").disabled = false;
    showToast("加载历史日志失败：" + e.message);
  }
}

function fmtJournalNtMetric(it) {
  if (it.nt_est_mid_yi !== null && it.nt_est_mid_yi !== undefined && it.nt_est_low_yi !== null && it.nt_est_high_yi !== null) {
    const lo = `${it.nt_est_low_yi >= 0 ? "+" : ""}${Number(it.nt_est_low_yi).toFixed(0)}`;
    const hi = `${it.nt_est_high_yi >= 0 ? "+" : ""}${Number(it.nt_est_high_yi).toFixed(0)}`;
    return `${fmtSignedYi(it.nt_est_mid_yi, 1)} [${lo}~${hi}]`;
  }
  return fmtNtRange(it.nt_est_low_yi, it.nt_est_high_yi);
}

function renderJournalList(items, totalCount = items.length, hasMore = false) {
  const sumBar = $("journal-summary-bar");
  const totalNet = items.reduce((acc, x) => acc + (x.total_net_flow_yi || 0), 0);
  const buyCnt = items.filter((x) => ["STRONG_BUY", "MODERATE_BUY"].includes(x.verdict_code)).length;
  const sellCnt = items.filter((x) => ["STRONG_SELL", "MODERATE_SELL"].includes(x.verdict_code)).length;
  const rotCnt = items.filter((x) => x.verdict_code === "ROTATION" || (x.rotation_desc || "").trim()).length;
  const pullbackCnt = items.filter((x) => x.verdict_code === "WAVE_PULLBACK").length;
  const conflictCnt = items.filter((x) => ["CONFLICT", "UNCERTAIN"].includes(x.verdict_code)).length;
  const candCnt = items.filter((x) => x.verdict_code === "ANOMALY_NEW_CHANNEL").length;
  const noteCnt = items.filter((x) => (x.user_note || "").trim() || (x.user_tags || "").trim()).length;
  const partialTag = totalCount > items.length ? `（已加载 <b>${items.length}</b> 条）` : "";
  const scopePrefix = totalCount > items.length ? "已加载" : "";

  sumBar.innerHTML = `
    <span>筛选命中 <b>${totalCount}</b> 个交易日${partialTag}</span>
    <span>${scopePrefix}合计净申赎：<b class="${flowColorClass(totalNet)}">${fmtSignedYi(totalNet, 1)}</b></span>
    <span>疑似买入 <b class="text-red">${buyCnt}</b> 天 · 疑似卖出 <b class="text-green">${sellCnt}</b> 天 · 含调仓 <b class="text-blue">${rotCnt}</b> 天${pullbackCnt ? ` · 波段回吐/反抽 <b>${pullbackCnt}</b> 天` : ""}${conflictCnt ? ` · 冲突/分歧 <b>${conflictCnt}</b> 天` : ""}${candCnt ? ` · 新通道候选 <b>${candCnt}</b> 天` : ""}</span>
    <span>含个人批注 <b>${noteCnt}</b> 条</span>
  `;

  const pagWrap = $("journal-pagination");
  const btnMore = $("btn-journal-load-more");
  if (pagWrap && btnMore) {
    if (hasMore && items.length < totalCount) {
      pagWrap.classList.remove("hidden");
      btnMore.textContent = `加载更多（已显示 ${items.length} / ${totalCount} 条）`;
      btnMore.disabled = false;
    } else {
      pagWrap.classList.add("hidden");
    }
  }

  const container = $("journal-list");
  if (!items.length) {
    container.innerHTML = `<div class="card empty-state">当前筛选条件下暂无历史日志记录</div>`;
    return;
  }

  container.innerHTML = items
    .map((it) => {
      const vCls = verdictStyleClass(it.verdict_code);
      const sb = stageBadge(it.data_stage, it.meta);
      const dots = (it.lamps || [])
        .map((l) => `<span class="lamp-dot ${escapeHtml(l.state)}" title="${escapeHtml(cleanCopy(l.name))}：${escapeHtml(cleanCopy(l.value_text))}"></span>`)
        .join("");
      const tagsHtml = (it.user_tags_list || []).map((t) => `<span class="tag-badge">${escapeHtml(t)}</span>`).join("");
      const hasNote = (it.user_note || "").trim() || tagsHtml;
      const ntDir = ntIntervalDirection(it.nt_est_low_yi, it.nt_est_high_yi);
      const tailBadge = it.meta?.tail_badge;
      const tailChip =
        tailBadge && tailBadge.active
          ? `<span class="group-chip" style="background:#FEF2F2;color:#DC2626;" title="主力核心池尾盘30分钟成交占比">${escapeHtml(cleanCopy(tailBadge.label || "尾盘异动"))}</span>`
          : "";
      const wrIt = it.meta?.wave_regime || it.meta?.direction_layer?.wave_regime || null;
      const waveChip =
        wrIt && (wrIt.regime_code === "BUY_WAVE" || wrIt.regime_code === "SELL_WAVE")
          ? `<span class="wave-pill wave-pill-sm ${escapeHtml(wrIt.regime_tone || "neutral")}" title="近5日 ${fmtSignedYi(wrIt.cum5_yi, 1)} · 近10日 ${fmtSignedYi(wrIt.cum10_yi, 1)}">${wrIt.regime_code === "BUY_WAVE" ? "偏买波段" : "偏卖波段"}${wrIt.regime_days >= 2 ? `·${wrIt.regime_days}日` : ""}</span>`
          : "";
      const stagePillHtml =
        it.data_stage !== "VERIFIED"
          ? `<span class="stage-pill ${sb.cls}">${escapeHtml(sb.text)}</span>`
          : "";
      const groupChips = (it.group_flows || [])
        .filter((g) => g.net_flow_yi !== null && Math.abs(g.net_flow_yi) >= 3.0)
        .sort((a, b) => Math.abs(b.net_flow_yi) - Math.abs(a.net_flow_yi))
        .slice(0, 5)
        .map((g) => {
          const gDir = ntIntervalDirection(g.nt_est_low_yi, g.nt_est_high_yi);
          const c = gDir === "buy" ? "buy" : gDir === "sell" ? "sell" : "";
          const txt = fmtShortNtBlock(g.nt_est_low_yi, g.nt_est_high_yi, g.net_flow_yi, g.nt_est_mid_yi);
          return `<span class="j-block-chip ${c}">${escapeHtml(g.group_name)} · ${escapeHtml(txt)}</span>`;
        })
        .join("");
      return `
        <div class="journal-card" data-date="${escapeHtml(it.trade_date)}">
          <div class="j-top">
            <div class="j-left">
              <span class="j-date">${escapeHtml(it.trade_date)}</span>
              <span class="j-weekday">${getWeekday(it.trade_date)}</span>
              <span class="verdict-pill ${vCls}" style="padding:3px 10px;font-size:12px;">${escapeHtml(cleanCopy(it.verdict_label))}</span>
              ${waveChip}
              ${stagePillHtml}
              ${tailChip}
              <span class="idx-chip">沪深300 <strong class="${flowColorClass(it.hs300_pct)}">${fmtPct(it.hs300_pct)}</strong></span>
            </div>
            <div class="j-right">
              <div class="mini-lamps" title="五维信号灯缩略">${dots}</div>
              <div class="j-metric">
                <div class="j-metric-lbl">全池净申赎</div>
                <div class="j-metric-val ${flowColorClass(it.total_net_flow_yi)}">${fmtSignedYi(it.total_net_flow_yi, 1)}</div>
              </div>
              <div class="j-metric">
                <div class="j-metric-lbl">国家队估算</div>
                <div class="j-metric-val ${ntDirColorClass(ntDir)}">${escapeHtml(fmtJournalNtMetric(it))}</div>
              </div>
              <div class="j-metric">
                <div class="j-metric-lbl">信号强度</div>
                <div class="j-metric-val">${Math.round(it.nt_confidence || 0)}</div>
              </div>
            </div>
          </div>
          <div class="j-summary">${escapeHtml(cleanCopy(it.auto_summary || ""))}</div>
          ${groupChips ? `<div class="j-blocks-strip">${groupChips}</div>` : ""}
          ${
            hasNote
              ? `<div class="j-note-preview"><span>📝 我的复盘：</span>${tagsHtml}<span>${escapeHtml(it.user_note || "")}</span></div>`
              : ""
          }
        </div>
      `;
    })
    .join("");

  container.querySelectorAll(".journal-card").forEach((card) => {
    card.onclick = () => openLogDrawer(card.dataset.date);
  });
}

/* ==================== 日志详情抽屉 & 个人笔记保存 ==================== */
async function openLogDrawer(tradeDate) {
  const seq = ++drawerReqSeq;
  if (drawerAbort) {
    try {
      drawerAbort.abort();
    } catch (_) {}
  }
  drawerAbort = typeof AbortController !== "undefined" ? new AbortController() : null;
  try {
    const { log, etf_details } = await apiGet(
      `/api/logs/${tradeDate}`,
      drawerAbort ? { signal: drawerAbort.signal } : {}
    );
    if (seq !== drawerReqSeq) return;
    state.drawerDate = log?.trade_date || tradeDate;
    $("drawer-date-title").textContent = `${log.trade_date} (${getWeekday(log.trade_date)})`;
    const tailTxt = log.meta?.tail_badge?.active ? ` · ${cleanCopy(log.meta.tail_badge.label)}` : "";
    const wrDrawer = log.meta?.wave_regime || log.meta?.direction_layer?.wave_regime || null;
    const waveTxt =
      wrDrawer && (wrDrawer.regime_code === "BUY_WAVE" || wrDrawer.regime_code === "SELL_WAVE")
        ? ` · ${cleanCopy(wrDrawer.regime_label)}${wrDrawer.regime_days >= 2 ? `(${wrDrawer.regime_days}日)` : ""}`
        : "";
    $("drawer-verdict-sub").textContent = `${cleanCopy(log.verdict_label)}${waveTxt} · 信号强度 ${Math.round(log.nt_confidence || 0)} · ${stageBadge(log.data_stage, log.meta).text}${tailTxt}`;
    $("drawer-auto-summary").textContent = cleanCopy(log.auto_summary || "");
    $("drawer-etf-title").textContent = `当日 ${(etf_details || []).length} 只宽基 ETF 明细`;

    $("drawer-group-blocks").innerHTML = (log.group_flows || [])
      .map((g) => {
        const nf = g.net_flow_yi;
        const gDir = ntIntervalDirection(g.nt_est_low_yi, g.nt_est_high_yi);
        const cls =
          nf === null || nf === undefined
            ? "flat"
            : gDir === "buy" && (g.nt_est_high_yi ?? 0) >= 1.0
            ? "buy"
            : gDir === "sell" && (g.nt_est_low_yi ?? 0) <= -1.0
            ? "sell"
            : "flat";
        const ntTxt = fmtShortNtBlock(g.nt_est_low_yi, g.nt_est_high_yi, nf, g.nt_est_mid_yi);
        const ntCls = ntTxt === "基本未动" ? "text-muted" : ntDirColorClass(gDir);
        return `
          <div class="gblock ${cls}" style="padding:9px 11px;cursor:default;">
            <div class="gblock-top" style="margin-bottom:3px;">
              <span class="gblock-name" style="font-size:12.5px;">${escapeHtml(g.group_name)}</span>
              <span class="gblock-idx-pct ${flowColorClass(g.index_pct)}">${fmtPct(g.index_pct)}</span>
            </div>
            <div class="${ntCls}" style="font-size:14px;font-weight:800;">${escapeHtml(ntTxt)}</div>
            <div style="font-size:11px;color:#8A94A6;">全池 <span class="${flowColorClass(nf)}">${fmtSignedYi(nf, 1)}</span></div>
          </div>
        `;
      })
      .join("");

    const ntDir = ntIntervalDirection(log.nt_est_low_yi, log.nt_est_high_yi);
    const drawerNtMain =
      log.nt_est_mid_yi !== null && log.nt_est_mid_yi !== undefined
        ? `${fmtSignedYi(log.nt_est_mid_yi, 1)}`
        : fmtNtRange(log.nt_est_low_yi, log.nt_est_high_yi);
    const drawerNtSub =
      log.nt_est_low_yi !== null && log.nt_est_high_yi !== null
        ? `区间 ${log.nt_est_low_yi >= 0 ? "+" : ""}${Number(log.nt_est_low_yi).toFixed(1)} ~ ${log.nt_est_high_yi >= 0 ? "+" : ""}${Number(log.nt_est_high_yi).toFixed(1)}亿`
        : "";
    $("drawer-metrics").innerHTML = `
      <div class="metric-box" style="padding:10px 12px;">
        <div class="metric-label">全池净申赎</div>
        <div class="metric-value ${flowColorClass(log.total_net_flow_yi)}" style="font-size:17px;">${fmtSignedYi(log.total_net_flow_yi, 2)}</div>
      </div>
      <div class="metric-box highlight-box" style="padding:10px 12px;">
        <div class="metric-label">国家队估算</div>
        <div class="metric-value ${ntDirColorClass(ntDir)}" style="font-size:15px;">${escapeHtml(drawerNtMain)}</div>
        ${drawerNtSub ? `<div style="font-size:11px;color:#64748B;margin-top:2px;">${escapeHtml(drawerNtSub)}</div>` : ""}
      </div>
      <div class="metric-box" style="padding:10px 12px;">
        <div class="metric-label">沪深300涨跌</div>
        <div class="metric-value ${flowColorClass(log.hs300_pct)}" style="font-size:17px;">${fmtPct(log.hs300_pct)}</div>
      </div>
    `;

    $("drawer-tags-input").value = log.user_tags || "";
    $("drawer-note-input").value = log.user_note || "";

    $("drawer-lamps").innerHTML = (log.lamps || [])
      .map((l) => {
        const wt = LAMP_WEIGHT_LABELS[l.id] ? `<span class="lamp-weight-tag">${LAMP_WEIGHT_LABELS[l.id]}</span>` : "";
        return `
        <div class="drawer-lamp-row">
          <div>
            <div style="font-weight:700;display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="lamp-dot ${escapeHtml(l.state)}"></span>${escapeHtml(cleanCopy(l.name))}${wt}
              <span style="font-weight:500;color:#64748B;">${escapeHtml(cleanCopy(l.value_text))}</span>
            </div>
            <div style="color:#475569;margin-top:3px;">${escapeHtml(cleanCopy(l.detail))}</div>
          </div>
          <strong style="color:#475569;white-space:nowrap;">${l.state === "na" ? "--" : Math.round(l.score) + "分"}</strong>
        </div>
      `;
      })
      .join("");

    $("drawer-etf-body").innerHTML = (etf_details || [])
      .map((r) => {
        const extraTip = [
          r.nt_dF_yi !== null && r.nt_dF_yi !== undefined ? `国家队估买卖 ${fmtSignedYi(r.nt_dF_yi, 2)}` : "",
          r.eff_ratio !== null && r.eff_ratio !== undefined ? `集中度 ${(r.eff_ratio * 100).toFixed(1)}%` : "",
        ]
          .filter(Boolean)
          .join(" ｜ ");
        return `
        <tr title="${escapeHtml(extraTip)}">
          <td class="code-cell">${escapeHtml(r.code)}<span class="code-sub">${escapeHtml(r.name || "")}</span></td>
          <td class="num ${flowColorClass(r.pct_chg)}">${fmtPct(r.pct_chg)}</td>
          <td class="num">${r.amount ? (r.amount / 1e8).toFixed(2) : "--"}</td>
          <td class="num">${r.amount_ratio ? Number(r.amount_ratio).toFixed(2) + "x" : "--"}</td>
          <td class="num ${flowColorClass(r.net_flow_yi)}">${r.flow_status === "split" ? "折算过滤" : fmtSignedYi(r.net_flow_yi, 2)}</td>
        </tr>
      `;
      })
      .join("");

    $("drawer-backdrop").classList.remove("hidden");
    $("log-drawer").classList.remove("hidden");
  } catch (e) {
    if (e?.name === "AbortError" || seq !== drawerReqSeq) return;
    showToast("加载单日详情失败：" + e.message);
  }
}

function closeLogDrawer() {
  drawerReqSeq++;
  if (drawerAbort) {
    try {
      drawerAbort.abort();
    } catch (_) {}
  }
  $("drawer-backdrop").classList.add("hidden");
  $("log-drawer").classList.add("hidden");
}

async function saveDrawerNote() {
  if (!state.drawerDate) return;
  try {
    await apiSend(`/api/logs/${state.drawerDate}/note`, "PUT", {
      user_note: $("drawer-note-input").value,
      user_tags: $("drawer-tags-input").value,
    });
    showToast(`已保存 ${state.drawerDate} 个人复盘笔记`);
    loadJournal(false);
  } catch (e) {
    showToast("保存失败：" + e.message);
  }
}

/* ==================== 视图 3：公告与双锚底牌 ==================== */
async function loadHoldingsAndAnnouncements() {
  try {
    const [hData, aData] = await Promise.all([apiGet("/api/holdings"), apiGet("/api/announcements")]);
    // 双时钟独立呈现：实名锚时钟 vs 结构锚时钟
    $("h-report-date").textContent = hData.named_anchor_report_date || hData.latest_report_date || "待同步";
    const namedAge = hData.named_anchor_age_days ?? hData.anchor_age_days;
    const namedAgeTxt = namedAge !== null && namedAge !== undefined ? `距今 ${namedAge} 天` : "";
    const fetchTxt = hData.last_fetched_at ? `最近刷新 ${hData.last_fetched_at.slice(0, 16)}` : "";
    const perTxt = hData.period_count ? `已存 ${hData.period_count} 期历史` : "";
    $("h-report-meta").textContent = [namedAgeTxt, perTxt, fetchTxt].filter(Boolean).join(" · ") || "来源：定期报告前十大持有人";

    if ($("h-struct-date")) {
      $("h-struct-date").textContent = hData.struct_anchor_report_date || hData.latest_struct_report_date || "待同步";
    }
    if ($("h-struct-meta")) {
      const scnt = hData.struct_covered_etfs || 0;
      const structAge = hData.struct_anchor_age_days;
      const structAgeTxt = structAge !== null && structAge !== undefined ? `距今 ${structAge} 天` : "";
      const sParts = [];
      if (structAgeTxt) sParts.push(structAgeTxt);
      if (scnt) sParts.push(`已覆盖 ${scnt} 只宽基`);
      $("h-struct-meta").textContent = sParts.length
        ? `${sParts.join(" · ")} · 机构持仓上限`
        : "最新机构持仓结构报告期";
    }

    // 季频总申赎与对冲比摘要
    if ($("holdings-gross-summary") && hData.gross_flows_summary && hData.gross_flows_summary.covered_etfs > 0) {
      const gf = hData.gross_flows_summary;
      const kcTxt = gf.aggregate_offset_kc !== null && gf.aggregate_offset_kc !== undefined
        ? `${(gf.aggregate_offset_kc * 100).toFixed(1)}%`
        : "--";
      const dailyKcTxt = gf.aggregate_daily_offset_kc !== null && gf.aggregate_daily_offset_kc !== undefined
        ? ` · 日内对冲比 ${(gf.aggregate_daily_offset_kc * 100).toFixed(1)}% (${gf.daily_offset_valid_etfs}只)`
        : "";
      $("holdings-gross-summary").textContent =
        `最新季频申赎（${gf.latest_period || "--"}，覆盖 ${gf.covered_etfs} 只）：总申购 ${gf.total_purchase_yi}亿份 / 总赎回 ${gf.total_redemption_yi}亿份 · 跨期对冲比 ${kcTxt}${dailyKcTxt}`;
    }

    $("h-total-val").textContent = hData.total_nt_value_yi ? `${hData.total_nt_value_yi.toLocaleString()} 亿` : "--";
    const candList = hData.candidate_holders || [];
    $("h-covered-cnt").textContent = `${hData.covered_etfs || 0} 只 / ${candList.length} 条观察`;
    if ($("h-cand-sub")) {
      const ts = hData.by_tier_summary || {};
      const parts = [];
      if (ts.A_HUIJIN) parts.push(`汇金 ${Number(ts.A_HUIJIN).toFixed(0)}亿`);
      if (ts.B_POLICY) parts.push(`政策机构 ${Number(ts.B_POLICY).toFixed(0)}亿`);
      if (ts.B_CANDIDATE) parts.push(`观察候选 ${Number(ts.B_CANDIDATE).toFixed(1)}亿(不计入主估算)`);
      $("h-cand-sub").textContent = parts.join(" · ") || "观察名单单独追踪，不计入主估算";
    }

    // 独立渲染观察候选层卡片（北京诚旸投资等）
    const candCard = $("candidate-holdings-card");
    const candWrap = $("candidate-holdings-list");
    if (candCard && candWrap) {
      if (candList.length) {
        candCard.classList.remove("hidden");
        candWrap.innerHTML = candList
          .map((c) => {
            const ratioTxt = c.hold_ratio !== null && c.hold_ratio !== undefined ? `${Number(c.hold_ratio).toFixed(2)}%` : "--";
            const valTxt = c.est_value_yi ? ` · 约${Number(c.est_value_yi).toFixed(1)}亿` : "";
            return `<span class="holder-tag tier-cand" title="仅独立观察追踪，不计入国家队主估算">${escapeHtml(c.code)} ${escapeHtml(c.etf_name || "")} · ${escapeHtml(c.holder_name || "北京诚旸投资（待核）")} ${ratioTxt}${valTxt} (${escapeHtml(c.report_date || "")})</span>`;
          })
          .join("");
      } else {
        candCard.classList.add("hidden");
        candWrap.innerHTML = "";
      }
    }

    try {
      renderEntitiesChart(hData.by_entity || []);
    } catch (ce) {
      console.error("Entities chart render error:", ce);
    }
    renderFeederQuarterly(hData.feeder_quarterly || [], hData.dual_anchor_etfs || []);
    renderHoldingsTable(hData.dual_anchor_etfs || hData.by_etf || []);
    renderAnnouncements(aData.items || []);
  } catch (e) {
    showToast("加载底牌与公告失败：" + e.message);
  }
}

function renderFeederQuarterly(items, dualEtfs) {
  const card = $("feeder-quarterly-card");
  const tbody = $("feeder-quarterly-body");
  if (!card || !tbody) return;
  if (!items || !items.length) {
    card.classList.add("hidden");
    tbody.innerHTML = "";
    return;
  }
  card.classList.remove("hidden");
  const nameMap = Object.fromEntries((dualEtfs || []).map((e) => [e.code, e.etf_name || ""]));
  const distinctCodes = new Set(items.map((x) => x.code));
  const latestPd = items.map((x) => x.event_date || "").sort().reverse()[0] || "--";
  if ($("feeder-quarterly-desc")) {
    $("feeder-quarterly-desc").textContent =
      `已归档 ${items.length} 条季频联接持仓记录，覆盖 ${distinctCodes.size} 只宽基 ETF（最新报告期 ${latestPd}，仅作结构参考，不作为买入信号）`;
  }
  const sorted = [...items].sort((a, b) => {
    const dCmp = String(b.event_date || "").localeCompare(String(a.event_date || ""));
    if (dCmp !== 0) return dCmp;
    const pa = a.payload || {};
    const pb = b.payload || {};
    const va = Number(pa.closing_shares_yi ?? pa.fund_investment_yi ?? 0);
    const vb = Number(pb.closing_shares_yi ?? pb.fund_investment_yi ?? 0);
    if (vb !== va) return vb - va;
    return String(a.code || "").localeCompare(String(b.code || ""));
  });
  tbody.innerHTML = sorted
    .map((ev) => {
      const p = ev.payload || {};
      const isExact = ev.source === "target_etf_quarterly";
      const srcBadge = isExact
        ? `<span class="group-chip" style="background:#EFF6FF;color:#1D4ED8;">目标ETF季报·守恒</span>`
        : `<span class="group-chip" style="background:#F5F3FF;color:#6D28D9;">联接季报·去重</span>`;
      const clsList = Array.isArray(p.dedup_share_classes) && p.dedup_share_classes.length
        ? ` (${p.dedup_share_classes.join("/")})`
        : "";
      const holderLbl = `${p.investor_type || "联接基金"}${clsList}`;
      const holdTxt =
        p.closing_shares_yi !== null && p.closing_shares_yi !== undefined
          ? `<strong>${Number(p.closing_shares_yi).toFixed(2)} 亿份</strong>`
          : p.fund_investment_yi !== null && p.fund_investment_yi !== undefined
          ? `<strong>${Number(p.fund_investment_yi).toFixed(2)} 亿元</strong>`
          : "--";
      const ratioTxt =
        p.closing_ratio_pct !== null && p.closing_ratio_pct !== undefined
          ? `${Number(p.closing_ratio_pct).toFixed(2)}%`
          : "--";
      const flowTxt =
        isExact && (p.purchase_shares_yi !== undefined || p.redemption_shares_yi !== undefined)
          ? `申 ${p.purchase_shares_yi !== null && p.purchase_shares_yi !== undefined ? Number(p.purchase_shares_yi).toFixed(2) : "--"} / 赎 ${p.redemption_shares_yi !== null && p.redemption_shares_yi !== undefined ? Number(p.redemption_shares_yi).toFixed(2) : "--"}`
          : "--";
      return `
        <tr>
          <td class="code-cell">${escapeHtml(ev.code)}<span class="code-sub">${escapeHtml(nameMap[ev.code] || "")}</span></td>
          <td>${escapeHtml(ev.event_date || "--")}</td>
          <td>${srcBadge}</td>
          <td style="white-space:normal;">${escapeHtml(holderLbl)}</td>
          <td class="num">${holdTxt}</td>
          <td class="num">${ratioTxt}</td>
          <td class="num">${escapeHtml(flowTxt)}</td>
        </tr>
      `;
    })
    .join("");
}

function renderEntitiesChart(entities) {
  const dom = $("chart-entities");
  if (typeof echarts === "undefined") {
    dom.innerHTML = `<div class="empty-state">图表组件未加载</div>`;
    return;
  }
  if (!state.charts.entities) {
    state.charts.entities = echarts.init(dom);
  }
  const ordered = [...entities].reverse();
  state.charts.entities.setOption(
    {
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (p) => {
          const item = ordered[p[0]?.dataIndex];
          return item ? `<b>${escapeHtml(item.entity_label)}</b> (${escapeHtml(item.entity_category)})<br/>覆盖 ETF：${item.etf_count} 只<br/>估算持仓：${item.est_value_yi} 亿元` : "";
        },
      },
      grid: { left: 120, right: 48, top: 12, bottom: 24 },
      xAxis: { type: "value", splitLine: { lineStyle: { color: "#F1F5F9" } }, axisLabel: { color: "#64748B", fontSize: 11 } },
      yAxis: {
        type: "category",
        data: ordered.map((x) => x.entity_label),
        axisLine: { lineStyle: { color: "#CBD5E1" } },
        axisLabel: { color: "#334155", fontSize: 12 },
      },
      series: [
        {
          type: "bar",
          data: ordered.map((x) => x.est_value_yi),
          barMaxWidth: 22,
          itemStyle: { color: "#2563EB", borderRadius: [0, 5, 5, 0] },
          label: { show: true, position: "right", fontSize: 11, color: "#1E293B", formatter: "{c}亿" },
        },
      ],
    },
    true
  );
}

function renderHoldingsTable(dualEtfs) {
  const tbody = $("holdings-table-body");
  if (!dualEtfs.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-state">尚未同步定期报告底牌，请点击右上角刷新</td></tr>`;
    return;
  }
  tbody.innerHTML = dualEtfs
    .map((ef) => {
      const coreBadge = ef.huijin_core ? `<span class="gblock-purity core" style="margin-left:5px;">核心</span>` : "";

      // 列2：实名持仓
      const abRatio = ef.nt_ab_ratio ?? ef.nt_ratio_sum ?? 0;
      const abVal = ef.nt_ab_value_yi ?? ef.nt_value_yi ?? 0;
      const abSh = ef.nt_ab_shares_yi;
      const namedRd = ef.named_report_date || ef.report_date || "";
      const namedCell =
        abRatio > 0
          ? `<strong class="text-red">${Number(abRatio).toFixed(2)}%</strong><span class="struct-sub">${abSh !== undefined && abSh !== null ? `${Number(abSh).toFixed(2)}亿份 · ` : ""}${Number(abVal).toFixed(1)}亿${namedRd ? ` (${escapeHtml(namedRd)})` : ""}</span>`
          : `<span class="text-muted">无实名记录</span><span class="struct-sub">${escapeHtml(namedRd || "--")}</span>`;

      // 列3：机构上限（直持 / 宽口径）
      let structCell = `<span class="text-muted">--</span>`;
      if (ef.struct_report_date) {
        const dTxt = ef.direct_inst_yi !== null && ef.direct_inst_yi !== undefined ? `${Number(ef.direct_inst_yi).toFixed(2)}亿份` : "--";
        const wTxt = ef.wide_inst_yi !== null && ef.wide_inst_yi !== undefined ? `${Number(ef.wide_inst_yi).toFixed(2)}亿份` : "--";
        const incTag = ef.inst_includes_internal === 1 ? "联接含入" : ef.inst_includes_internal === 0 ? "联接单列" : "";
        structCell = `<strong class="text-blue">直 ${dTxt}</strong><span class="struct-sub">宽 ${wTxt}${incTag ? ` · ${incTag}` : ""} (${escapeHtml(ef.struct_report_date)})</span>`;
      }

      // 列4：季度申赎与对冲比
      let grossCell = `<span class="text-muted">--</span>`;
      if (ef.gross_flow_period) {
        const pTxt = ef.gross_purchase_yi !== null && ef.gross_purchase_yi !== undefined ? `${Number(ef.gross_purchase_yi).toFixed(1)}` : "--";
        const rTxt = ef.gross_redemption_yi !== null && ef.gross_redemption_yi !== undefined ? `${Number(ef.gross_redemption_yi).toFixed(1)}` : "--";
        const kcTxt = ef.gross_offset_kc !== null && ef.gross_offset_kc !== undefined ? `对冲比 ${(Number(ef.gross_offset_kc) * 100).toFixed(0)}%` : "对冲比 --";
        grossCell = `<strong>${kcTxt}</strong><span class="struct-sub">申 ${pTxt} / 赎 ${rTxt}亿份 (${escapeHtml(ef.gross_flow_period)})</span>`;
      }

      // 列5：当前持仓估算 [区间]
      let invCell = `<span class="text-muted">--</span>`;
      if (ef.h_est_yi !== null && ef.h_est_yi !== undefined) {
        const pctTxt = ef.total_shares_yi > 0 ? ` (${((ef.h_est_yi / ef.total_shares_yi) * 100).toFixed(1)}%)` : "";
        const stTag =
          ef.anchor_status === "STRUCT_BOUND_INIT"
            ? " · 比例截顶"
            : ef.anchor_status === "STRUCT_ONLY"
            ? " · 结构兜底"
            : "";
        invCell = `<strong>${Number(ef.h_est_yi).toFixed(2)}亿份${pctTxt}</strong><span class="inv-bar-sub">[${Number(ef.h_low_yi ?? 0).toFixed(2)} ~ ${Number(ef.h_high_yi ?? 0).toFixed(2)}]${stTag}</span>`;
      }

      // 列6：持有人明细
      const abTags = (ef.holders_ab || ef.holders || []).map((h) => {
        const cls = h.entity_tier === "A_HUIJIN" ? "tier-a" : "tier-b";
        const rTxt = h.hold_ratio ? ` ${Number(h.hold_ratio).toFixed(1)}%` : "";
        const shTxt = h.hold_shares_yi ? ` (${Number(h.hold_shares_yi).toFixed(1)}亿份)` : h.est_value_yi ? ` (${h.est_value_yi}亿)` : "";
        return `<span class="holder-tag ${cls}" title="${escapeHtml(h.holder_name || "")}">${escapeHtml(h.entity_label || "")}${rTxt}${shTxt}</span>`;
      });
      const candTags = (ef.holders_candidate || []).map((h) => {
        const rTxt = h.hold_ratio ? ` ${Number(h.hold_ratio).toFixed(1)}%` : "";
        return `<span class="holder-tag tier-cand" title="观察名单：不计入主估算 (${escapeHtml(h.holder_name || "")})">[观察] 北京诚旸投资（待核）${rTxt}</span>`;
      });
      const cTags = (ef.holders_longterm || []).map((h) => {
        const rTxt = h.hold_ratio ? ` ${Number(h.hold_ratio).toFixed(1)}%` : "";
        return `<span class="holder-tag tier-c" title="长线配置机构 (${escapeHtml(h.holder_name || "")})">[长线] ${escapeHtml(h.entity_label || "社保/养老")}${rTxt}</span>`;
      });
      const allTags = [...abTags, ...candTags, ...cTags].join("") || `<span class="text-muted">前十大未命中白名单主体</span>`;

      return `
        <tr>
          <td class="code-cell">${escapeHtml(ef.code)}<span class="code-sub">${escapeHtml(ef.etf_name)}</span>${coreBadge}</td>
          <td class="num">${namedCell}</td>
          <td class="num">${structCell}</td>
          <td class="num">${grossCell}</td>
          <td class="num">${invCell}</td>
          <td style="white-space:normal;"><div class="holder-tags">${allTags}</div></td>
        </tr>
      `;
    })
    .join("");
}

function renderAnnouncements(items) {
  const list = $("ann-list");
  if (!items.length) {
    list.innerHTML = `<div class="empty-state">近 5 年未检索到符合严格条件的官方主体事件</div>`;
    return;
  }
  list.innerHTML = items
    .map((a) => {
      const cat = a.event_category || "主体股权/要约事件";
      const isSellCat = cat.includes("减持") || cat.includes("退出") || a.action === "减持";
      const isExecEtf = Number(a.is_executed_etf || 0) === 1;
      const isEtfCat = !isSellCat && (isExecEtf || cat.includes("ETF"));
      const catStyle = isSellCat
        ? "background:#F0FDF4;color:#16A34A;"
        : isEtfCat
        ? "background:#FEF2F2;color:#DC2626;"
        : "background:#F1F5F9;color:#475569;";
      const structPill = a.asset_scope && a.action && a.stage
        ? `<span class="group-chip" style="background:${isExecEtf ? "#FEF3C7;color:#B45309;" : "#F8FAFC;color:#64748B;"}">${escapeHtml(a.asset_scope)} · ${escapeHtml(a.action)} · ${escapeHtml(a.stage)}</span>`
        : "";
      const execBadge = isExecEtf
        ? `<span class="group-chip" style="background:#DC2626;color:#FFFFFF;">短窗激活</span>`
        : "";
      return `
      <div class="ann-item">
        <div>
          <a href="${escapeHtml(safeHttpUrl(a.url))}" target="_blank" rel="noopener">${escapeHtml(a.title)}</a>
          <div class="ann-meta">
            ${execBadge}
            <span class="group-chip" style="${catStyle}">${escapeHtml(cat)}</span>
            ${structPill}
            <span class="group-chip" style="background:#EFF6FF;color:#1D4ED8;">${escapeHtml(a.matched_keyword)}</span>
            <span>${escapeHtml(a.publish_date)}</span>
            <span>${escapeHtml(a.org_name || a.source || "")}</span>
          </div>
        </div>
      </div>
    `;
    })
    .join("");
}

/* ==================== 视图 4：设置与 Webhook 测试 ==================== */
function readSettingsForm() {
  const rawBf = $("set-backfill-days").value.trim();
  const rawAlertFlow = $("set-alert-flow").value.trim();
  return {
    auto_start_enabled: $("set-autostart").checked,
    auto_schedule_time: ($("set-schedule-time")?.value || "22:30").trim(),
    backfill_days: rawBf === "" ? 1250 : Number.isFinite(Number(rawBf)) ? Number(rawBf) : rawBf,
    notify_health_alerts: $("set-health-notify") ? $("set-health-notify").checked : true,
    notify_daily_summary: $("set-daily-summary").checked,
    notify_wave_daily_repeat: $("set-wave-daily-repeat") ? $("set-wave-daily-repeat").checked : false,
    notify_announcements: $("set-ann-notify").checked,
    auto_calibrate_thresholds: $("set-auto-calibrate").checked,
    scale_bs_pct: state.scaleBsPct,
    alert_flow_yi: rawAlertFlow === "" ? 150 : Number.isFinite(Number(rawAlertFlow)) ? Number(rawAlertFlow) : rawAlertFlow,
    notify_win_toast: $("set-win-toast").checked,
    feishu_enabled: $("set-feishu-enabled").checked,
    feishu_webhook: $("set-feishu-webhook").value.trim(),
    feishu_secret: $("set-feishu-secret").value.trim(),
    wecom_enabled: $("set-wecom-enabled").checked,
    wecom_webhook: $("set-wecom-webhook").value.trim(),
    personal_wechat_enabled: $("set-pwx-enabled").checked,
    personal_wechat_provider: $("set-pwx-provider").value,
    personal_wechat_key: $("set-pwx-key").value.trim(),
    custom_webhook_enabled: $("set-custom-enabled").checked,
    custom_webhook_url: $("set-custom-url").value.trim(),
  };
}

function syncScaleBsControls() {
  const tabs = $("set-scale-bs-tabs");
  if (!tabs) return;
  const autoOn = $("set-auto-calibrate")?.checked !== false;
  tabs.querySelectorAll(".seg-btn").forEach((b) => {
    const val = Number(b.dataset.bs);
    b.classList.toggle("active", Math.abs(val - state.scaleBsPct) < 0.005);
    b.disabled = !autoOn;
  });
}

async function loadSettings() {
  try {
    const [s, nh] = await Promise.all([apiGet("/api/settings"), apiGet("/api/notifications")]);
    $("set-autostart").checked = !!s.auto_start_enabled;
    if ($("set-schedule-time")) {
      $("set-schedule-time").value = s.auto_schedule_time || "22:30";
    }
    if ($("set-autostart-hint") && s.autostart_info) {
      const ai = s.autostart_info;
      $("set-autostart-hint").textContent = ai.enabled
        ? `已启用：工作日 ${ai.schedule_time || "22:30"} 自动巡检`
        : "注册本地定时巡检，工作日 22:30 核实，关机错过自动补跑";
      $("set-autostart-hint").title = ai.next_run ? `下次计划：${ai.next_run}` : "";
    }
    if ($("set-health-notify")) {
      $("set-health-notify").checked = s.notify_health_alerts !== false;
    }
    $("set-backfill-days").value = s.backfill_days ?? 1250;
    $("set-daily-summary").checked = !!s.notify_daily_summary;
    if ($("set-wave-daily-repeat")) {
      $("set-wave-daily-repeat").checked = !!s.notify_wave_daily_repeat;
    }
    $("set-ann-notify").checked = s.notify_announcements !== false;
    $("set-auto-calibrate").checked = s.auto_calibrate_thresholds !== false;
    state.scaleBsPct = Number(s.scale_bs_pct ?? 0.65);
    syncScaleBsControls();
    $("set-alert-flow").value = s.alert_flow_yi ?? 150;
    $("set-alert-flow").disabled = $("set-auto-calibrate").checked;
    if (s.current_scale) {
      const sc = s.current_scale;
      const tm = sc.T_m ?? sc.medium_flow_yi;
      const ts = sc.T_s ?? sc.strong_flow_yi;
      const rot = sc.rotation_side_yi;
      const bs = sc.b_s_pct ?? state.scaleBsPct;
      const modeTxt = sc.mode === "auto" ? `动态标尺(${Number(bs).toFixed(2)}%)` : "固定门槛";
      const pctNote = sc.strong_aum_pct ? `占前日规模 ${sc.strong_aum_pct}% · ` : "";
      $("set-scale-live-hint").textContent = `${modeTxt}：温和 ±${tm}亿 / 强信号 ±${ts}亿`;
      $("set-scale-live-hint").title = `${pctNote}调仓单边线 ±${rot}亿`;
    }
    $("set-win-toast").checked = s.notify_win_toast !== false;
    $("set-feishu-enabled").checked = !!s.feishu_enabled;
    $("set-feishu-webhook").value = s.feishu_webhook || "";
    $("set-feishu-secret").value = s.feishu_secret || "";
    $("set-wecom-enabled").checked = !!s.wecom_enabled;
    $("set-wecom-webhook").value = s.wecom_webhook || "";
    $("set-pwx-enabled").checked = !!s.personal_wechat_enabled;
    $("set-pwx-provider").value = s.personal_wechat_provider || "serverchan";
    $("set-pwx-key").value = s.personal_wechat_key || "";
    $("set-custom-enabled").checked = !!s.custom_webhook_enabled;
    $("set-custom-url").value = s.custom_webhook_url || "";

    const tbody = $("notify-history-body");
    const items = nh.items || [];
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">暂无提醒发送记录</td></tr>`;
    } else {
      const stageLabelMap = {
        VERIFIED: "已核实",
        SHARES_PARTIAL: "部分份额",
        MARKET_PRELIM: "盘面初判",
        ANNOUNCEMENT: "官方公告",
        HEALTH: "健康预警",
      };
      tbody.innerHTML = items
        .map(
          (n) => `
          <tr>
            <td>${escapeHtml(n.sent_at)}</td>
            <td>${escapeHtml(n.trade_date)}</td>
            <td><span class="group-chip">${escapeHtml(stageLabelMap[n.stage] || n.stage)}</span></td>
            <td>${escapeHtml(cleanCopy(n.title))}</td>
            <td>${escapeHtml((n.channels || []).join(", ") || "-")}</td>
          </tr>
        `
        )
        .join("");
    }
  } catch (e) {
    showToast("加载设置失败：" + e.message);
  }
}

async function saveSettings() {
  const btn = $("btn-save-settings");
  const origTxt = btn ? btn.textContent : "保存全部设置";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "保存并校验中...";
  }
  try {
    const payload = readSettingsForm();
    const res = await apiSend("/api/settings", "PUT", payload);
    const extra = [res.autostart_message, res.recompute_message].filter(Boolean).join(" · ");
    showToast(extra ? `设置已保存 · ${extra}` : "设置已保存", 3600);
    await loadSettings();
    pollStatus();
  } catch (e) {
    showToast("保存设置失败：" + e.message, 4000);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = origTxt;
    }
  }
}

async function triggerSync(force = false) {
  try {
    const res = await apiSend("/api/sync", "POST", { force });
    showToast(res.message);
    pollStatus();
  } catch (e) {
    showToast("触发同步失败：" + e.message);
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
      $("btn-toggle-lamps").textContent = expanded ? "收起信号拆解" : "查看信号拆解";
    };
  }

  if ($("btn-toggle-etf-cols")) {
    $("btn-toggle-etf-cols").onclick = () => {
      const tbl = $("etf-detail-table");
      if (!tbl) return;
      const showAll = tbl.classList.toggle("show-all-cols");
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
  let kwTimer = null;
  $("journal-keyword").oninput = () => {
    clearTimeout(kwTimer);
    kwTimer = setTimeout(() => loadJournal(false), 250);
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
    window.open(`/api/logs/export?${q.toString()}`, "_blank");
  };
  $("btn-export-csv").onclick = () => {
    const q = buildJournalQueryParams();
    q.set("fmt", "csv");
    window.open(`/api/logs/export?${q.toString()}`, "_blank");
  };

  // 抽屉
  $("btn-close-drawer").onclick = closeLogDrawer;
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
  $("btn-open-methodology").onclick = () => $("method-modal").classList.remove("hidden");
  $("btn-close-method").onclick = () => $("method-modal").classList.add("hidden");
  $("method-modal").onclick = (e) => {
    if (e.target === $("method-modal")) $("method-modal").classList.add("hidden");
  };

  // 设置与测试推送
  $("set-auto-calibrate").onchange = () => {
    $("set-alert-flow").disabled = $("set-auto-calibrate").checked;
    syncScaleBsControls();
  };
  if ($("set-scale-bs-tabs")) {
    $("set-scale-bs-tabs").querySelectorAll(".seg-btn").forEach((btn) => {
      btn.onclick = () => {
        if (btn.disabled) return;
        state.scaleBsPct = Number(btn.dataset.bs) || 0.65;
        syncScaleBsControls();
      };
    });
  }
  $("btn-save-settings").onclick = saveSettings;
  document.querySelectorAll("[data-test-channel]").forEach((btn) => {
    btn.onclick = async () => {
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

  window.addEventListener("resize", () => {
    Object.values(state.charts).forEach((c) => c && c.resize());
  });
}

window.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  loadDashboard();
  pollStatus();
  setInterval(pollStatus, 2500);
});
