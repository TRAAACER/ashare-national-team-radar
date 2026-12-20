/* B1 / B2 冻结状态及只读展示。判断和门控均以服务端结果为准。 */
function _sidecarHs300StateMeta(st, side) {
  if (st === "CORROBORATED") {
    if (side === 1) return { label: "双条件协同买入", cls: "buy" };
    if (side === -1) return { label: "双条件协同卖出", cls: "sell" };
  }
  if (st === "WATCH") {
    if (side === 1) return { label: "单项观察（偏买）", cls: "warn" };
    if (side === -1) return { label: "单项观察（偏卖）", cls: "warn" };
    return { label: "单项观察", cls: "warn" };
  }
  if (st === "ABSTAIN") return { label: "未达双条件门槛", cls: "neutral" };
  if (st === "CONFLICT") return { label: "广度与总量反向冲突", cls: "warn" };
  if (st === "SPLIT") return { label: "拆合份排除后不足3只", cls: "neutral" };
  if (st === "WAIT") return { label: "待次日收盘定格", cls: "preview" };
  if (st === "INCOMPLETE") return { label: "当日份额/净值待补全", cls: "neutral" };
  if (st === "UNIT_NOT_VERIFIED") return { label: "基准量口径未核验", cls: "warn" };
  if (st === "MISSING_VOLUME") return { label: "缺少基准成交量", cls: "neutral" };
  if (st === "INSUFFICIENT_HISTORY") return { label: "历史滚动窗口不足60日", cls: "neutral" };
  if (st === "UNPROVEN_TIMESTAMP") return { label: "时间戳未获证", cls: "warn" };
  if (st === "CALIBRATION_WINDOW") return { label: "2021–2022 冻结校准期", cls: "neutral" };
  return { label: "暂无独立验证", cls: "neutral" };
}

function _fmtSidecarPct(ratio) {
  if (!isFiniteNum(ratio)) return "--";
  const pct = Number(ratio) * 100;
  return `${pct > 0 ? "+" : ""}${pct.toFixed(1)}%`;
}

function _bjMillis(stamp) {
  if (!stamp) return NaN;
  const s = String(stamp).trim().replace(" ", "T");
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(s)) return NaN;
  // 兼容旧库的北京时间无偏移字符串。显式时区一律先归一到同一瞬间。
  return Date.parse(/(Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : s + "+08:00");
}

function _fmtShortBjStamp(stamp) {
  const ms = _bjMillis(stamp);
  if (!Number.isFinite(ms)) return "";
  return new Date(ms + 8 * 3600000).toISOString().slice(0, 16).replace("T", " ");
}

function _sidecarFreezeStateMeta(mod, settledStates) {
  if (!mod) return { code: "INCOMPLETE", tag: "资料待补齐", cls: "state-incomplete", stampTxt: "" };
  if (mod.strict_replay_state === "WAIT" && !mod.provisional_ready) {
    return { code: "INCOMPLETE", tag: "资料待补齐", cls: "state-incomplete", stampTxt: "" };
  }
  const rawFs = String(mod.freeze_status || "");
  let code = rawFs;
  if (!code) {
    const st = String(mod.strict_replay_state || "");
    if (st === "CALIBRATION_WINDOW") code = "CALIBRATION";
    else if (st === "WAIT" && mod.provisional_ready) code = "PREVIEW";
    else if (settledStates.includes(st)) code = mod.frozen_at || mod.ledger_recorded_at ? "FROZEN" : "ELIGIBLE";
    else code = "INCOMPLETE";
  }

  const gateRaw = mod.effective_gate_at || (mod.data_ready_at && mod.earliest_next_close
    ? (_bjMillis(mod.data_ready_at) > _bjMillis(mod.earliest_next_close) ? mod.data_ready_at : mod.earliest_next_close)
    : (mod.earliest_next_close || mod.data_ready_at || ""));
  const gateShort = _fmtShortBjStamp(gateRaw);
  const frozenShort = _fmtShortBjStamp(mod.frozen_at || mod.ledger_recorded_at || "");

  if (code === "FROZEN") {
    const rk = String(mod.ledger_record_kind || "");
    const kindLbl = rk === "historical_replay" ? "历史回放" : (rk === "late_arrival" ? "迟到定格" : "台账已定格");
    return {
      code: "FROZEN",
      tag: kindLbl,
      cls: "state-frozen",
      stampTxt: frozenShort ? `定格 ${frozenShort}` : (gateShort ? `门槛 ${gateShort}` : ""),
    };
  }
  if (code === "ELIGIBLE") {
    return {
      code: "ELIGIBLE",
      tag: "达标待入账",
      cls: "state-eligible",
      stampTxt: gateShort ? `门槛 ${gateShort}` : "",
    };
  }
  if (code === "PREVIEW") {
    return {
      code: "PREVIEW",
      tag: "实盘预览",
      cls: "state-preview",
      stampTxt: gateShort ? `最早定格 ${gateShort}` : "待次日收盘",
    };
  }
  if (code === "CALIBRATION") {
    return {
      code: "CALIBRATION",
      tag: "历史校准期",
      cls: "state-incomplete",
      stampTxt: "",
    };
  }
  return {
    code: "INCOMPLETE",
    tag: "资料待补齐",
    cls: "state-incomplete",
    stampTxt: "",
  };
}

function renderSidecarEvidence(sidecar, latestReady, latestLog) {
  const card = $("sidecar-evidence-card");
  const hsBox = $("sidecar-hs300-box");
  const rbBox = $("sidecar-bounds-box");
  if (!card || !hsBox || !rbBox) return;

  // 只投影当前日志同日的结果。异日数据必须走下方单独标注日期的既往结果。
  const sameDay = mod => !latestLog?.trade_date || mod?.trade_date === latestLog.trade_date ? mod : null;
  const hs = sameDay(sidecar?.hs300_corroboration);
  const hsRob = sidecar?.hs300_corroboration_rob || null;
  const rb = sameDay(sidecar?.reduction_lower_bound);
  // fallback 也必须服从当前交易日的截止边界，不把达标待入账等同于已定格。
  function prior(mod, current, allowed) {
    const cutoff = current?.trade_date || latestLog?.trade_date;
    if (!getWeekday(mod?.trade_date) || !getWeekday(cutoff) || mod.trade_date >= cutoff) return null;
    if (!allowed.includes(mod.strict_replay_state)) return null;
    const meta = _sidecarFreezeStateMeta(mod, allowed);
    return ["FROZEN", "ELIGIBLE"].includes(meta.code) ? mod : null;
  }
  const hsSettledStates = ["CORROBORATED", "WATCH", "ABSTAIN", "CONFLICT", "SPLIT"];
  const rbSettledStates = ["READY"];
  const lrHs = prior(latestReady?.hs300_corroboration, hs, hsSettledStates);
  const lrRb = prior(latestReady?.reduction_lower_bound, rb, rbSettledStates);

  if (!hs && !rb && !lrHs && !lrRb) {
    card.classList.add("hidden");
    for (const box of [hsBox, rbBox]) {
      box.replaceChildren();
      box.removeAttribute("data-freeze-status");
    }
    return;
  }
  card.classList.remove("hidden");

  // --- 左栏：B1 沪深300四管理人双条件协同 ---
  const hsFreeze = _sidecarFreezeStateMeta(hs, hsSettledStates);
  const hsSettled = ["ELIGIBLE", "FROZEN"].includes(hsFreeze.code) && hsSettledStates.includes(hs?.strict_replay_state);
  const hsIsProvisional = hsFreeze.code === "PREVIEW" && hs?.strict_replay_state === "WAIT" && hs.provisional_ready;
  const hsDisplayState = hsIsProvisional ? hs.provisional_state :
    (!hsSettled && hsSettledStates.includes(hs?.strict_replay_state) ? "INCOMPLETE" : hs?.strict_replay_state);
  const hsDisplaySide = hsIsProvisional ? hs.provisional_side : hs?.side;
  const hsWatchReason = hsIsProvisional ? hs?.provisional_watch_reason : hs?.watch_reason;
  const hsMeta = hsDisplayState === "WAIT" && !hsIsProvisional
    ? { label: "资料尚未就绪", cls: "neutral" }
    : _sidecarHs300StateMeta(hsDisplayState, hsDisplaySide);

  let hsWatchTag = "";
  if (hsDisplayState === "WATCH" && hsWatchReason) {
    const wrLbl = hsWatchReason === "B_ONLY" ? "仅广度达标" : (hsWatchReason === "M_ONLY" ? "仅总量达标" : "");
    if (wrLbl) hsWatchTag = `<span class="sidecar-attr-chip">${escapeHtml(wrLbl)}</span>`;
  }
  let hsConcTag = "";
  if (hs && (hsSettled || hsIsProvisional) && isFiniteNum(hs.top1_leg_share) && hs.top1_leg_code && Math.abs(hs.top1_leg_share) >= 0.5) {
    const pctVal = (Number(hs.top1_leg_share) * 100).toFixed(1);
    hsConcTag = `<span class="sidecar-attr-chip" title="四只合计净流中单一最大同向腿占比">单腿集中 ${escapeHtml(hs.top1_leg_code)} ${pctVal}%</span>`;
  }
  const hsRevTag = hs?.revision_diff?.detected
    ? `<span class="sidecar-rev-chip" title="上游源数据在定格后发生修订，页面仍展示原不可变定格结论">源数据已修订·沿用原定格</span>`
    : "";

  let hsMetricsHtml = "";
  if (hs && (hsSettled || hsIsProvisional) && isFiniteNum(hs.third_ratio) && isFiniteNum(hs.total_ratio)) {
    const legParts = Object.entries(hs.leg_flows_yi || {})
      .map(([c, v]) => `${c} ${v === null || v === undefined ? "折算跳过" : fmtSignedYi(v, 1)}`)
      .join(" · ");
    hsMetricsHtml = `
      <div class="sidecar-kv-row">
        <span>第3大广度比 <strong>${escapeHtml(_fmtSidecarPct(hs.third_ratio))}</strong></span>
        <span>四只合计比 <strong>${escapeHtml(_fmtSidecarPct(hs.total_ratio))}</strong></span>
        <span>四只净流 <strong class="${flowColorClass(hs.total_flow_yi)}">${fmtSignedYi(hs.total_flow_yi, 1)}</strong></span>
      </div>
      <div class="sidecar-sub">${escapeHtml(legParts || "沪深300四管理人：159919 / 510300 / 510310 / 510330")}</div>
    `;
  } else if (hs) {
    const missTxt = (hs.missing_codes || []).length ? `（缺 ${hs.missing_codes.join(", ")}）` : "";
    const stageTxt = latestLog && latestLog.data_stage !== "VERIFIED" ? "当日官方份额未完全核实，" : "";
    hsMetricsHtml = `<div class="sidecar-sub">${escapeHtml(stageTxt + hsMeta.label + missTxt)}</div>`;
  }

  // 并行对照各自读取服务端投影，不借用主影子的状态、方向或可见时间。
  function comparisonRow(mod, label) {
    if (!mod?.trade_date || mod.trade_date !== hs?.trade_date) return "";
    const freeze = _sidecarFreezeStateMeta(mod, hsSettledStates);
    const preview = freeze.code === "PREVIEW" && mod.strict_replay_state === "WAIT" && mod.provisional_ready;
    const settled = ["FROZEN", "ELIGIBLE"].includes(freeze.code) && hsSettledStates.includes(mod.strict_replay_state);
    if (!preview && !settled) return "";
    const meta = preview ? _sidecarHs300StateMeta(mod.provisional_state, mod.provisional_side)
      : _sidecarHs300StateMeta(mod.strict_replay_state, mod.side);
    const metrics = isFiniteNum(mod.third_ratio) && isFiniteNum(mod.total_ratio)
      ? `广度 ${_fmtSidecarPct(mod.third_ratio)} · 总量 ${_fmtSidecarPct(mod.total_ratio)}` : "";
    return `<div class="sidecar-rob-row">${escapeHtml(label)}（只读 · ${escapeHtml(freeze.tag)}）
      <span class="sidecar-pill sidecar-pill-sm ${meta.cls}">${escapeHtml(meta.label)}</span>
      <span>${escapeHtml(metrics)}</span></div>`;
  }
  const hsRobHtml = comparisonRow(hsRob, "月度稳健对照") +
    comparisonRow(sidecar?.hs300_corroboration_floorrob, "60日成交量地板对照");

  let hsCandsHtml = "";
  // 仅使用 API 按时钟投影的公开快照。跨半年时不能沿用上一期候选榜。
  const observed = hs?.trade_date || latestLog?.trade_date || "";
  const period = observed.slice(0, 4) + (observed.slice(5, 7) <= "06" ? "H1" : "H2");
  const candidates = (hsSettled || hsIsProvisional) ? hs.semiannual_large_buy_candidates : lrHs?.semiannual_large_buy_candidates;
  const candObj = candidates?.period === period ? candidates : null;
  if (candObj && Array.isArray(candObj.top_candidates) && candObj.top_candidates.length) {
    const topTxt = candObj.top_candidates
      .slice(0, 3)
      .map((x) => `${x.code} ${Number(x.cum_buy_yi).toFixed(0)}亿${x.above_20yi ? "★" : ""}`)
      .join(" · ");
    hsCandsHtml = `<div class="sidecar-cand-row">${escapeHtml(candObj.period)} 同向大额候选（${escapeHtml(candObj.corroborated_buy_days)}日）：${escapeHtml(topTxt)}</div>`;
  }

  let hsFallbackHtml = "";
  if (!hsSettled && lrHs && (!hs || lrHs.trade_date !== hs.trade_date)) {
    const lrMeta = _sidecarHs300StateMeta(lrHs.strict_replay_state, lrHs.side);
    hsFallbackHtml = `
      <div class="sidecar-fallback-row">
        <span class="sidecar-fb-tag">最近${escapeHtml(_sidecarFreezeStateMeta(lrHs, hsSettledStates).tag)} ${escapeHtml(lrHs.trade_date)}</span>
        <span class="sidecar-pill ${lrMeta.cls}">${escapeHtml(lrMeta.label)}</span>
        <span>广度 ${escapeHtml(_fmtSidecarPct(lrHs.third_ratio))} · 总量 ${escapeHtml(_fmtSidecarPct(lrHs.total_ratio))}</span>
      </div>
    `;
  }

  const hsObsDate = hs?.trade_date || "--";
  const hsMetaLine = [
    `观察日 ${hsObsDate}`,
    hsFreeze.stampTxt || "",
  ].filter(Boolean).join(" · ");

  hsBox.setAttribute("data-freeze-status", hsFreeze.code);
  hsBox.innerHTML = `
    <div class="sidecar-panel-head">
      <span class="sidecar-panel-title">沪深300四管理人双条件协同</span>
      <span class="sidecar-head-meta">
        <span class="sidecar-freeze-tag ${hsFreeze.cls}" data-freeze-status="${escapeHtml(hsFreeze.code)}">${escapeHtml(hsFreeze.tag)}</span>
        <span class="sidecar-time-tag">${escapeHtml(hsMetaLine)}</span>
      </span>
    </div>
    <div class="sidecar-main-row">
      <span class="sidecar-pill ${hsMeta.cls}">${escapeHtml(hsMeta.label)}</span>
      ${hsWatchTag}
      ${hsConcTag}
      ${hsRevTag}
      <span class="sidecar-note-inline">2021–2022 冻结阈值 · 仅认新浪成交量</span>
    </div>
    ${hsMetricsHtml}
    ${hsRobHtml}
    ${hsCandsHtml}
    ${hsFallbackHtml}
  `;

  // --- 右栏：B2 跨期减持可验证下界 ---
  const rbFreeze = _sidecarFreezeStateMeta(rb, rbSettledStates);
  const rbSettled = ["ELIGIBLE", "FROZEN"].includes(rbFreeze.code) && rb?.strict_replay_state === "READY";
  const rbIsProvisional = rbFreeze.code === "PREVIEW" && rb?.strict_replay_state === "WAIT" && rb.provisional_ready;

  function _rbBadge(obj) {
    if (!obj) return { label: "暂无下界数据", cls: "neutral" };
    if (obj.strict_replay_state === "INCOMPLETE") return { label: "当日全池份额待补全", cls: "neutral" };
    if (obj.strict_replay_state === "NO_ANCHOR") return { label: "尚无共同实名锚", cls: "neutral" };
    if (obj.strict_replay_state === "WAIT" && !obj.provisional_ready) return { label: "资料尚未就绪", cls: "neutral" };
    if (obj.strict_replay_state === "UNPROVEN_TIMESTAMP") return { label: "时间戳未获证", cls: "warn" };
    if (obj === rb && !rbSettled && !rbIsProvisional) return { label: "资料待补齐，暂不判断", cls: "neutral" };
    if (obj.pool_reduction_confirmed_10 && !isFiniteNum(obj.net_lb_10_yi)) return { label: "下界金额缺失", cls: "warn" };
    if (obj.pool_reduction_confirmed_10) return { label: `${obj === rb && rbIsProvisional ? "预览" : "证实"}全池净减 ≥ ${Number(obj.net_lb_10_yi).toFixed(1)}亿`, cls: "sell" };
    if ((obj.breach_count_10 || 0) > 0) return { label: `单品越界 ${obj.breach_count_10} 只（全池未证净减）`, cls: "warn" };
    return { label: "无跨期越界证据", cls: "neutral" };
  }

  const rbMeta = _rbBadge(rb);
  const rbRevTag = rb?.revision_diff?.detected
    ? `<span class="sidecar-rev-chip" title="上游源数据在定格后发生修订，页面仍展示原不可变定格结论">源数据已修订·沿用原定格</span>`
    : "";

  let rbMetricsHtml = "";
  if (rb && (rbSettled || rbIsProvisional)) {
    const chips = (rb.breach_etfs_10 || [])
      .slice(0, 4)
      .map((b) => `<span class="sidecar-etf-chip" title="实名锚 ${escapeHtml(b.h_yi)}亿份 vs 挂牌 ${escapeHtml(b.s_yi)}亿份">${escapeHtml(b.code)} ${isFiniteNum(b.min_reduction_10_yi) ? `≥${Number(b.min_reduction_10_yi).toFixed(0)}亿` : "--"}</span>`)
      .join("");
    rbMetricsHtml = `
      <div class="sidecar-kv-row">
        <span>共同实名锚 <strong>${escapeHtml(rb.anchor_report_date || "--")}</strong></span>
        <span>10%主下界 <strong class="${rb.net_lb_10_yi > 0 ? "text-green" : "text-muted"}">${fmtSignedYi(rb.net_lb_10_yi, 1)}</strong> (${escapeHtml(rb.breach_count_10)}只)</span>
        <span>20%压力 <strong class="${rb.net_lb_20_yi > 0 ? "text-green" : "text-muted"}">${fmtSignedYi(rb.net_lb_20_yi, 1)}</strong> (${escapeHtml(rb.breach_count_20)}只)</span>
      </div>
      ${chips ? `<div class="sidecar-chip-row">${chips}</div>` : `<div class="sidecar-sub">全池保留单只负项以容纳池内换仓；无越界不代表未减持</div>`}
    `;
  } else if (rb) {
    const missTxt = (rb.missing_codes || []).length ? `，缺 ${rb.missing_codes.slice(0, 4).join(", ")}` : "";
    rbMetricsHtml = `<div class="sidecar-sub">${escapeHtml(rbMeta.label)}（覆盖 ${escapeHtml(rb.n_etf ?? 0)}/${escapeHtml(rb.n_expected_seen ?? 0)} 只${escapeHtml(missTxt)}）</div>`;
  }

  let rbFallbackHtml = "";
  if (!rbSettled && lrRb && (!rb || lrRb.trade_date !== rb.trade_date)) {
    const lrRbMeta = _rbBadge(lrRb);
    rbFallbackHtml = `
      <div class="sidecar-fallback-row">
        <span class="sidecar-fb-tag">最近${escapeHtml(_sidecarFreezeStateMeta(lrRb, rbSettledStates).tag)} ${escapeHtml(lrRb.trade_date)}</span>
        <span class="sidecar-pill ${lrRbMeta.cls}">${escapeHtml(lrRbMeta.label)}</span>
        <span>锚 ${escapeHtml(lrRb.anchor_report_date || "--")} · 10% ${fmtSignedYi(lrRb.net_lb_10_yi, 1)}</span>
      </div>
    `;
  }

  const rbObsDate = rb?.trade_date || "--";
  const rbMetaLine = [
    `观察日 ${rbObsDate}`,
    rbFreeze.stampTxt || "",
  ].filter(Boolean).join(" · ");

  rbBox.setAttribute("data-freeze-status", rbFreeze.code);
  rbBox.innerHTML = `
    <div class="sidecar-panel-head">
      <span class="sidecar-panel-title">跨期减持可验证下界</span>
      <span class="sidecar-head-meta">
        <span class="sidecar-freeze-tag ${rbFreeze.cls}" data-freeze-status="${escapeHtml(rbFreeze.code)}">${escapeHtml(rbFreeze.tag)}</span>
        <span class="sidecar-time-tag">${escapeHtml(rbMetaLine)}</span>
      </span>
    </div>
    <div class="sidecar-main-row">
      <span class="sidecar-pill ${rbMeta.cls}">${escapeHtml(rbMeta.label)}</span>
      ${rbRevTag}
      <span class="sidecar-note-inline">同价敞口下界 · 非卖出回款</span>
    </div>
    ${rbMetricsHtml}
    ${rbFallbackHtml}
  `;
}

// 不自行比较金额、推导方向或组织混合快照。差异标记与原记录均由服务端按同一时钟投影。
function mainVerdictNotice(log, compact = false) {
  const frozen = log?.frozen_main_verdict;
  if (log?.main_verdict_differs !== true || !log.trade_date || frozen?.trade_date !== log.trade_date) return "";
  const label = frozen.verdict_label || RAW_ENUM_DISPLAY_MAP[frozen.verdict_code]
    || (frozen.verdict_code === "QUIET" ? "暂无明显异动" : "未记录终判标签");
  const kind = frozen.record_kind === "historical_replay" ? "历史回放"
    : frozen.record_kind === "late_arrival" ? "迟到定格" : "原定格";
  const stamp = _fmtShortBjStamp(frozen.recorded_at);
  const fields = {
    verdict_code: "终判", verdict_label: "终判", data_stage: "核实状态",
    total_net_flow_yi: "全池净申赎", nt_est_low_yi: "估算下限", nt_est_mid_yi: "估算中值",
    nt_est_high_yi: "估算上限", nt_confidence: "信号强度",
  };
  const changes = Array.isArray(log.main_verdict_changed_fields)
    ? [...new Set(log.main_verdict_changed_fields.map((key) => fields[key]).filter(Boolean))].join("、") : "";
  const title = `当前重算与台账有差异${changes ? `（${changes}）` : ""}。${kind}终判为「${label}」`;
  if (compact) return title;
  const snapshot = [title];
  if (isFiniteNum(frozen.nt_est_mid_yi)) snapshot.push(`估算中值 ${fmtSignedYi(frozen.nt_est_mid_yi, 2)}`);
  if (isFiniteNum(frozen.nt_est_low_yi) && isFiniteNum(frozen.nt_est_high_yi)) {
    snapshot.push(`区间 ${fmtSignedYi(frozen.nt_est_low_yi, 2)} 至 ${fmtSignedYi(frozen.nt_est_high_yi, 2)}`);
  }
  if (isFiniteNum(frozen.total_net_flow_yi)) snapshot.push(`全池净申赎 ${fmtSignedYi(frozen.total_net_flow_yi, 2)}`);
  if (isFiniteNum(frozen.nt_confidence)) snapshot.push(`信号强度 ${Math.round(frozen.nt_confidence)}`);
  if (stamp) snapshot.push(`入账于北京时间 ${stamp}`);
  return snapshot.join(" · ") + "。主判标签、金额和摘要展示当前重算结果。";
}

function renderMainVerdictNotice(target, log) {
  const message = mainVerdictNotice(log);
  target.textContent = message;
  target.classList.toggle("hidden", !message);
}
