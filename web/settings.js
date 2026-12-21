/* ==================== 视图 4：设置与 Webhook 测试 ==================== */
function readSettingsForm() {
  const rawBf = $("set-backfill-days").value.trim();
  const rawAlertFlow = $("set-alert-flow").value.trim();
  return {
    // 计划任务状态未知时只提交其余设置，避免恢复查询后误改任务。
    ...($("set-autostart").disabled ? {} : {
      auto_start_enabled: $("set-autostart").checked,
      auto_schedule_time: ($("set-schedule-time")?.value || "22:30").trim(),
    }),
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

// 推送历史加载失败时仍允许编辑设置。切页不丢失未提交的表单。
let savedRevision = 0;
function editSettings() {
  editRevision++;
  $("settings-unsaved").classList.remove("hidden");
}

async function loadNotificationHistory() {
  const request = historyRequests.begin();
  try {
    const history = await apiGet("/api/notifications", request.options);
    if (!request.current()) return;
    if (!Array.isArray(history?.items)) throw new Error("提醒记录不完整");
    const tbody = $("notify-history-body");
    const items = history.items;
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
  } catch {
    if (!request.current()) return;
    const tbody = $("notify-history-body");
    tbody.innerHTML = '<tr><td colspan="5" class="empty-state">提醒记录读取失败 <button class="btn btn-sm">重试</button></td></tr>';
    tbody.querySelector("button").onclick = loadNotificationHistory;
  }
}

async function loadSettings() {
  loadNotificationHistory();
  if (settingsReady && savedRevision !== editRevision) return;
  const request = settingsRequests.begin();
  const revision = editRevision;
  if (!settingsReady) {
    $("btn-save-settings").disabled = true;
    document.querySelector("#view-settings .settings-grid").inert = true;
  }
  try {
    const s = await apiGet("/api/settings", request.options);
    if (!request.current() || revision !== editRevision) return;
    const unavailable = s.autostart_info?.mode === "unavailable";
    $("set-autostart").disabled = unavailable;
    $("set-autostart").checked = !!s.auto_start_enabled;
    $("set-schedule-time").disabled = unavailable;
    if ($("set-schedule-time")) {
      $("set-schedule-time").value = s.auto_schedule_time || "22:30";
    }
    if ($("set-autostart-hint") && s.autostart_info) {
      const ai = s.autostart_info;
      $("set-autostart-hint").textContent = unavailable
        ? "计划任务状态暂不可用，保留原设置"
        : ai.enabled && ai.matches_current_dir === false
        ? `已启用但指向旧目录（${ai.registered_workdir || "其他位置"}），点击「保存全部设置」可切换到当前目录`
        : ai.enabled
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

    readError("settings");
    settingsReady = true;
  } catch (e) {
    if (request.current()) readError("settings", "设置未更新：" + e.message, loadSettings);
  } finally {
    if (request.current()) {
      $("btn-save-settings").disabled = !settingsReady || settingsSaving;
      document.querySelector("#view-settings .settings-grid").inert = !settingsReady;
    }
  }
}

async function saveSettings() {
  if (!settingsReady || settingsSaving) return;
  settingsSaving = true;
  settingsRequests.cancel();
  const revision = editRevision;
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
    // 保存期间继续编辑时，回读不能覆盖刚输入的新值。
    savedRevision = revision;
    if (revision === editRevision) {
      $("settings-unsaved").classList.add("hidden");
      // 即使回读失败，也不让已提交的密钥明文停留在表单。
      document.querySelectorAll("#view-settings input[type=password]").forEach(input => {
        if (input.value) input.value = "********";
      });
      if (state.currentView === "settings") await loadSettings();
    } else showToast("设置已保存，后续编辑尚未提交");
    pollStatus(true);
  } catch (e) {
    showToast("保存设置失败：" + e.message, 4000);
  } finally {
    settingsSaving = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = origTxt;
    }
  }
}
