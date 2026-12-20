/* 日志筛选、分页、单日详情和个人笔记。 */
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
  clearTimeout(journalTimer);
  const request = journalRequests.begin();
  const more = $("btn-journal-load-more");
  more.disabled = true;
  const query = buildJournalQueryParams();
  const start = query.get("start_date"), end = query.get("end_date");
  const reversed = start && end && start > end;
  for (const id of ["btn-export-md", "btn-export-csv"]) $(id).disabled = Boolean(reversed);
  $("journal-list").setAttribute("aria-busy", "true");
  query.set("compact", "true");
  const key = query.toString();
  const isAppend = append === true && key === journalQuery;
  const reqOffset = isAppend ? state.journalOffset : 0;
  query.set("limit", String(state.journalPageSize));
  query.set("offset", String(reqOffset));
  try {
    if (reversed) throw new Error("起始日期不能晚于结束日期");
    const res = await apiGet(`/api/logs?${query}`, request.options);
    if (!request.current()) return;
    if (!Array.isArray(res?.items)) throw new Error("日志数据不完整");
    const batch = res.items;
    if (batch.some(item => !getWeekday(item?.trade_date))) throw new Error("日志日期格式错误");
    const previous = isAppend ? state.journalItems : [];
    const seen = new Set(previous.map((x) => x.trade_date));
    const added = batch.filter(({ trade_date }) => {
      if (seen.has(trade_date)) return false;
      seen.add(trade_date);
      return true;
    });
    journalQuery = key;
    state.journalItems = previous.concat(added);
    state.journalTotal = Number(res.total ?? state.journalItems.length);
    // 翻页游标按服务端已消费条数前进，重叠日期只渲染一次。
    state.journalOffset = reqOffset + batch.length;
    const hasMore = batch.length > 0 && res.has_more && state.journalOffset < state.journalTotal;
    renderJournalList(state.journalItems, state.journalTotal, hasMore, previous.length);
    readError("journal");
  } catch (e) {
    if (!request.current()) return;
    if (key !== journalQuery) {
      journalQuery = null;
      state.journalItems = [];
      state.journalOffset = state.journalTotal = 0;
      $("journal-pagination").classList.add("hidden");
      $("journal-list").replaceChildren();
      $("journal-summary-bar").replaceChildren();
    }
    readError("journal", reversed ? e.message : "加载历史日志失败：" + e.message,
      reversed ? null : () => loadJournal(isAppend));
  } finally {
    if (request.current()) {
      more.disabled = false;
      $("journal-list").setAttribute("aria-busy", "false");
    }
  }
}

function fmtJournalNtMetric(it) {
  if ([it.nt_est_mid_yi, it.nt_est_low_yi, it.nt_est_high_yi].every(isFiniteNum)) {
    const lo = `${it.nt_est_low_yi >= 0 ? "+" : ""}${Number(it.nt_est_low_yi).toFixed(0)}`;
    const hi = `${it.nt_est_high_yi >= 0 ? "+" : ""}${Number(it.nt_est_high_yi).toFixed(0)}`;
    return `${fmtSignedYi(it.nt_est_mid_yi, 1)} [${lo}~${hi}]`;
  }
  return fmtNtRange(it.nt_est_low_yi, it.nt_est_high_yi);
}

function renderJournalList(items, totalCount = items.length, hasMore = false, start = 0) {
  const sumBar = $("journal-summary-bar");
  const known = items.filter(x => isFiniteNum(x.total_net_flow_yi));
  const totalNet = known.length ? known.reduce((acc, x) => acc + Number(x.total_net_flow_yi), 0) : null;
  const missing = items.length - known.length;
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
    <span>筛选命中 <b>${escapeHtml(totalCount)}</b> 个交易日${partialTag}</span>
    <span>${scopePrefix}合计净申赎：<b class="${flowColorClass(totalNet)}">${fmtSignedYi(totalNet, 1)}</b>${missing ? `（${missing} 天待披露）` : ""}</span>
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

  const cards = items.slice(start)
    .map((it) => {
      const vCls = verdictStyleClass(it.verdict_code);
      const sb = stageBadge(it.data_stage, it.meta);
      const dots = (it.lamps || [])
        .map((l) => `<span class="lamp-dot ${escapeHtml(l.state)}" title="${escapeHtml(cleanCopy(l.name))}：${escapeHtml(cleanCopy(l.value_text))}"></span>`)
        .join("");
      const tagsHtml = (it.user_tags_list || []).map((t) => `<span class="tag-badge">${escapeHtml(t)}</span>`).join("");
      const verdictNotice = mainVerdictNotice(it, true);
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
          ? `<span class="wave-pill wave-pill-sm ${escapeHtml(wrIt.regime_tone || "neutral")}" title="近5日 ${fmtSignedYi(wrIt.cum5_yi, 1)} · 近10日 ${fmtSignedYi(wrIt.cum10_yi, 1)}">${wrIt.regime_code === "BUY_WAVE" ? "偏买波段" : "偏卖波段"}${wrIt.regime_days >= 2 ? `·${escapeHtml(wrIt.regime_days)}日` : ""}</span>`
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
        <div class="journal-card" role="button" tabindex="0" data-date="${escapeHtml(it.trade_date)}">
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
          ${verdictNotice ? `<div class="broken-anchor-callout j-main-verdict" role="note">${escapeHtml(verdictNotice)}</div>` : ""}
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

  if (start === 0) container.replaceChildren();
  container.insertAdjacentHTML("beforeend", cards);
}

/* ==================== 日志详情抽屉 & 个人笔记保存 ==================== */
async function openLogDrawer(tradeDate) {
  const request = drawerRequests.begin();
  try {
    const { log, etf_details } = await apiGet(
      `/api/logs/${encodeURIComponent(tradeDate)}`,
      request.options
    );
    if (!request.current()) return;
    if (log?.trade_date !== tradeDate || !getWeekday(tradeDate)) throw new Error("详情日期不符，请重新载入");
    $("drawer-date-title").textContent = `${log.trade_date} (${getWeekday(log.trade_date)})`;
    const tailTxt = log.meta?.tail_badge?.active ? ` · ${cleanCopy(log.meta.tail_badge.label)}` : "";
    const wrDrawer = log.meta?.wave_regime || log.meta?.direction_layer?.wave_regime || null;
    const waveTxt =
      wrDrawer && (wrDrawer.regime_code === "BUY_WAVE" || wrDrawer.regime_code === "SELL_WAVE")
        ? ` · ${cleanCopy(wrDrawer.regime_label)}${wrDrawer.regime_days >= 2 ? `(${wrDrawer.regime_days}日)` : ""}`
        : "";
    $("drawer-verdict-sub").textContent = `${cleanCopy(log.verdict_label)}${waveTxt} · 信号强度 ${Math.round(log.nt_confidence || 0)} · ${stageBadge(log.data_stage, log.meta).text}${tailTxt}`;
    renderMainVerdictNotice($("drawer-main-verdict-callout"), log);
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
      isFiniteNum(log.nt_est_low_yi) && isFiniteNum(log.nt_est_high_yi)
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

    state.drawerDate = tradeDate;
    $("drawer-backdrop").classList.remove("hidden");
    $("log-drawer").querySelector(".drawer-body").scrollTop = 0;
    showDialog("log-drawer", "btn-close-drawer");
  } catch (e) {
    if (e?.name === "AbortError" || !request.current()) return;
    showToast("加载单日详情失败：" + e.message);
  }
}

function closeLogDrawer() {
  drawerRequests.cancel();
  state.drawerDate = null;
  $("drawer-backdrop").classList.add("hidden");
  hideDialog("log-drawer");
}

async function saveDrawerNote() {
  const date = state.drawerDate;
  const button = $("btn-save-note");
  if (!date || button.disabled) return;
  button.disabled = true;
  try {
    await apiSend(`/api/logs/${encodeURIComponent(date)}/note`, "PUT", {
      user_note: $("drawer-note-input").value,
      user_tags: $("drawer-tags-input").value,
    });
    showToast(`已保存 ${date} 个人复盘笔记`);
    if (state.currentView === "journal") loadJournal(false);
  } catch (e) {
    showToast("保存失败：" + e.message);
  } finally {
    button.disabled = false;
  }
}
