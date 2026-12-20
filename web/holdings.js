/* ==================== 视图 3：公告与双锚底牌 ==================== */
async function loadHoldingsAndAnnouncements() {
  const request = holdingsRequests.begin();
  $("view-holdings").setAttribute("aria-busy", "true");
  try {
    // 两个数据源互不依赖，任一超时都不应阻塞另一块内容。
    await Promise.all([loadHoldings(request), loadAnnouncements(request)]);
  } finally {
    if (request.current()) $("view-holdings").setAttribute("aria-busy", "false");
  }
}

async function loadAnnouncements(request) {
  try {
    const data = await apiGet("/api/announcements", request.options);
    if (!request.current()) return;
    if (!Array.isArray(data?.items)) throw new Error("公告数据不完整");
    renderAnnouncements(data.items);
    readError("holdings", "", null, "announcements");
  } catch (e) {
    if (request.current()) readError("holdings", "公告未更新：" + e.message, loadHoldingsAndAnnouncements, "announcements");
  }
}

async function loadHoldings(request) {
  try {
    const hData = await apiGet("/api/holdings", request.options);
    if (!request.current()) return;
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
    } else if ($("holdings-gross-summary")) {
      $("holdings-gross-summary").textContent = "尚无可用的季频申赎数据";
    }
    // 接口在无实名记录或无有效价格时也可能给出累计零值。
    $("h-total-val").textContent = isFiniteNum(hData.total_nt_value_yi) && hData.total_nt_value_yi > 0 ? `${hData.total_nt_value_yi.toLocaleString()} 亿` : "--";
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

    renderEntitiesChart(hData.by_entity || []);
    renderHoldingsRegimeNote(hData.disclosure_regime_note || null);
    renderReductionBoundReview(hData.reduction_bound_review || [], hData.reduction_bound_review_error);
    renderFeederQuarterly(hData.feeder_quarterly || [], hData.dual_anchor_etfs || []);
    renderHoldingsTable(hData.dual_anchor_etfs || hData.by_etf || []);
    readError("holdings");
  } catch (e) {
    if (request.current()) readError("holdings", "底牌未更新：" + e.message, loadHoldingsAndAnnouncements);
  }
}

function renderHoldingsRegimeNote(note) {
  const box = $("holdings-regime-note");
  const txt = $("holdings-regime-text");
  if (!box || !txt) return;
  if (note && note.active) {
    box.classList.remove("hidden");
    txt.textContent = `${note.title || ""}：${note.detail || ""}`;
  } else {
    box.classList.add("hidden");
    txt.textContent = "";
  }
}

function renderReductionBoundReview(reviews, error = "") {
  const card = $("holdings-reduction-review-card");
  const tbody = $("holdings-reduction-review-body");
  if (!card || !tbody) return;
  const message = $("holdings-reduction-review-error");
  message.textContent = error || "";
  message.classList.toggle("hidden", !error);
  card.querySelector("details").classList.toggle("hidden", Boolean(error));
  if (error) {
    card.classList.remove("hidden");
    tbody.replaceChildren();
    return;
  }
  if (!Array.isArray(reviews) || !reviews.length) {
    card.classList.add("hidden");
    tbody.innerHTML = "";
    return;
  }
  card.classList.remove("hidden");
  tbody.innerHTML = reviews
    .map((rv) => {
      const hasDhk = isFiniteNum(rv.direct_feeder_hk_lb_yi);
      const dhkTip = `目标ETF季报守恒联接 ${rv.direct_feeder_covered_etfs || 0} 只 + 北向名义持有 ${rv.northbound_covered_etfs || 0} 只（不含反推与其他公募；不与中报结构重复扣减）`;
      const dhkLb = hasDhk
        ? `<strong class="${rv.direct_feeder_hk_lb_yi > 0 ? "text-green" : "text-muted"}">${fmtSignedYi(rv.direct_feeder_hk_lb_yi, 1)}</strong>${rv.direct_feeder_hk_breach !== null && rv.direct_feeder_hk_breach !== undefined ? ` (${escapeHtml(rv.direct_feeder_hk_breach)}只)` : ""}`
        : `<span class="text-muted">--</span>`;
      const stLb = isFiniteNum(rv.struct_inst_lb_yi)
        ? `<strong class="${rv.struct_inst_lb_yi > 0 ? "text-green" : "text-muted"}">${fmtSignedYi(rv.struct_inst_lb_yi, 1)}</strong>${rv.struct_breach !== null && rv.struct_breach !== undefined ? ` (${escapeHtml(rv.struct_breach)}只)` : ""}`
        : `<span class="text-muted">--</span>`;
      const stDirLb = isFiniteNum(rv.struct_direct_lb_yi)
        ? `<strong class="${rv.struct_direct_lb_yi > 0 ? "text-green" : "text-muted"}">${fmtSignedYi(rv.struct_direct_lb_yi, 1)}</strong>${rv.struct_direct_at_least_20yi !== null && rv.struct_direct_at_least_20yi !== undefined ? ` (≥20亿 ${escapeHtml(rv.struct_direct_at_least_20yi)}只)` : ""}`
        : `<span class="text-muted">--</span>`;
      const baseChk = rv.direct_feeder_hk_checked_at && rv.direct_feeder_hk_checked_at > (rv.check_at || "")
        ? rv.direct_feeder_hk_checked_at
        : (rv.check_at || "--");
      const chkTxt = rv.struct_checked_at ? `${baseChk} / 结构 ${rv.struct_checked_at}` : baseChk;
      return `
        <tr>
          <td>${escapeHtml(rv.quarter_end)}</td>
          <td>${escapeHtml(rv.anchor_report_date)}</td>
          <td class="num ${rv.daily_net_lb_10_yi > 0 ? "text-green" : "text-muted"}">${fmtSignedYi(rv.daily_net_lb_10_yi, 1)}</td>
          <td class="num ${rv.report_net_lb_yi > 0 ? "text-green" : "text-muted"}"><strong>${fmtSignedYi(rv.report_net_lb_yi, 1)}</strong></td>
          <td class="num"${hasDhk ? ` title="${escapeHtml(dhkTip)}"` : ""}>${dhkLb}</td>
          <td class="num">${escapeHtml(rv.daily_breach_10)} / ${escapeHtml(rv.report_breach)}</td>
          <td class="num">${stLb}</td>
          <td class="num">${stDirLb}</td>
          <td>${escapeHtml(chkTxt)}</td>
        </tr>
      `;
    })
    .join("");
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
  drawChart("entities", entities, "暂无主体持仓数据", () => paintEntitiesChart(entities));
}

function paintEntitiesChart(entities) {
  const dom = $("chart-entities");
  if (!state.charts.entities) {
    state.charts.entities = echarts.init(dom);
  }
  const ordered = [...entities].reverse();
  state.charts.entities.setOption(
    {
      animation: !matchMedia("(prefers-reduced-motion: reduce)").matches,
      tooltip: {
        confine: true,
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (p) => {
          const item = ordered[p[0]?.dataIndex];
          return item ? `<b>${escapeHtml(item.entity_label)}</b> (${escapeHtml(item.entity_category)})<br/>覆盖 ETF：${escapeHtml(item.etf_count)} 只<br/>估算持仓：${escapeHtml(item.est_value_yi)} 亿元` : "";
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
      const abVal = ef.nt_ab_value_yi ?? ef.nt_value_yi;
      const abSh = ef.nt_ab_shares_yi;
      const namedRd = ef.named_report_date || ef.report_date || "";
      const namedCell =
        abRatio > 0
          ? `<strong class="text-red">${Number(abRatio).toFixed(2)}%</strong><span class="struct-sub">${abSh !== undefined && abSh !== null ? `${Number(abSh).toFixed(2)}亿份 · ` : ""}${isFiniteNum(abVal) ? Number(abVal).toFixed(1) + "亿" : "--"}${namedRd ? ` (${escapeHtml(namedRd)})` : ""}</span>`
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
        const range = isFiniteNum(ef.h_low_yi) && isFiniteNum(ef.h_high_yi)
          ? `[${Number(ef.h_low_yi).toFixed(2)} ~ ${Number(ef.h_high_yi).toFixed(2)}]` : "--";
        invCell = `<strong>${Number(ef.h_est_yi).toFixed(2)}亿份${pctTxt}</strong><span class="inv-bar-sub">${range}${stTag}</span>`;
      }

      // 列6：持有人明细
      const abTags = (ef.holders_ab || ef.holders || []).map((h) => {
        const cls = h.entity_tier === "A_HUIJIN" ? "tier-a" : "tier-b";
        const rTxt = h.hold_ratio ? ` ${Number(h.hold_ratio).toFixed(1)}%` : "";
        const shTxt = h.hold_shares_yi ? ` (${Number(h.hold_shares_yi).toFixed(1)}亿份)` : h.est_value_yi ? ` (${escapeHtml(h.est_value_yi)}亿)` : "";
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
      const url = safeHttpUrl(a.url);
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
          <a href="${escapeHtml(url)}" ${url === "#" ? 'aria-disabled="true" tabindex="-1"' : 'target="_blank"'} rel="noopener noreferrer">${escapeHtml(a.title)}</a>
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
