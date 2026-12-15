# GJDJK 定期维护与前瞻复核 SOP（给后续 AI Agent 的执行手册）

> **适用版本**：GJDJK `v4.6.1+`
> **配套协议**：[docs/PROSPECTIVE_EVAL_PROTOCOL.md](PROSPECTIVE_EVAL_PROTOCOL.md)
> **触发机制**：[src/maintenance.py](../src/maintenance.py) 在每日巡检/同步时自动检测维护窗口，命中待办时通过 Win11 置顶卡片弹窗提醒用户，并附带对应任务指令。

---

## 一、必须最先阅读的 4 条核心红线（NEVER VIOLATE）

1. **严禁借定期维护之名重新拟合参数（防过拟合与自毁盲测）**：
   - 未积累到新的完整增持 / 减持 / 静默周期，且未同时满足 [docs/PROSPECTIVE_EVAL_PROTOCOL.md](PROSPECTIVE_EVAL_PROTOCOL.md) 全部硬晋级门槛之前，**严禁**修改：
     - Layer 1 守恒库存核权重与核心公式；
     - Layer 2 波段门槛与主告警推送规则；
     - B1 沪深 300 四管理人主影子冻结阈值（`B=0.04805960187702434`, `M=0.43287107501885630`）及 `rob`、`floorrob` 对照阈值；
     - B2 跨期减持下界日频 `10% / 20%` 两档容差。
2. **严禁破坏不可变前瞻台账与只读基准库**：
   - 严禁绕过触发器删改 `shadow_evidence_ledger` 与 `input_revision_log`；
   - 严禁修改只读离线回测库 `data/backtest_5y.db` 与冻结测试夹具 `tests/fixtures/backtest_fixture.db`；
   - 严禁把 `provenance_cutover_date`（`2026-12-15`）之前的历史存量行补盖当前时间戳。
3. **严禁把 C1 匿名险资排除法写入生产硬上界或实名锚**：
   - 已知非目标险资排除法（如 `159629`）仅允许作为半年度只读人工参考报告输出，不得自动扣减生产上界或沿用为下一期实名锚。
4. **先本地验证、不擅自推送 GitHub**：
   - 任何代码/配置改动完成后，必须运行：
     ```powershell
     .venv\Scripts\python.exe -m pytest --ignore=tests/e2e -q
     .venv\Scripts\python.exe -m pytest tests/e2e -q
     ```
   - 除非用户明确要求，否则不要执行 `git push`。

---

## 二、4 类标准维护任务清单

### 任务 A：`holiday_calendar:{target_year}` — 每年 12 月下旬校对次年 A 股休市日历
- **自动弹窗窗口**：每年 `12 月 20 日 ～ 次年 1 月 31 日`（只要目标年份尚未进入 `config/a_share_holidays.yaml` 的 `verified_years`）。
- **为什么必须做**：B1 / B2 与前瞻台账的定格门控 `earliest_next_close` 依赖离线确定性日历 `config/a_share_holidays.yaml`，未核验的预估休市日若与国务院/交易所最终调休不一致，会导致长假前后定格日期算错。
- **精确执行步骤**：
  1. 查阅国务院办公厅与上交所 / 深交所发布的 `{target_year}` 年全年节假日休市安排官方公告（仅录周一至周五休市日，不含周末）。
  2. 编辑 [config/a_share_holidays.yaml](../config/a_share_holidays.yaml)：
     - 核对并更新 `holidays["{target_year}"]` 为官方正式休市日期列表；
     - 将 `{target_year}` 从 `provisional_years` 移入 `verified_years`；
     - 按法定节假日规律补录 `{target_year + 1}` 到 `holidays` 与 `provisional_years`（确保下一年全年不越界）。
  3. 校验日历与回归测试：
     ```powershell
     .venv\Scripts\python.exe -m pytest tests/test_v461_prospective_integrity.py tests/test_maintenance_reminders.py tests/test_review_evidence.py tests/test_review_api.py -v
     ```
  4. 验证观察日和下一收盘日跨年的情况，确认两个年份都存在有效休市表且不在 provisional_years 内。暂定年份只计审计，核准后不改既有记录。
  5. 确认 `GET /api/maintenance` 中 `holiday_calendar:{target_year}` 已自动清零（无需手工标记完成，因 `verified_years` 变更即自动消警）。

---

### 任务 B：`semiannual_review:{year}-annual` — 每年 4 月初（年报季后半年度体检与盲测对账）
### 任务 C：`semiannual_review:{year}-interim` — 每年 9 月初（中报季后半年度体检与盲测对账）
- **自动弹窗窗口**：
  - 年报季窗口：每年 `4 月 1 日 ～ 5 月 15 日`（复核上一年度 `{year - 1}-12-31` 年报）；
  - 中报季窗口：每年 `9 月 1 日 ～ 10 月 15 日`（复核当年 `{year}-06-30` 中报）。
- **核心目标**：只核对事实、修补披露制度/标的池漂移、给前瞻盲测台账打分，**不调算法阈值**。
- **4 步精确执行清单**：
  1. **核查定期报告披露制度与联接白名单（`config/watchlist.yaml`）**：
     - 查询本地 `data/gjdjk.db` 的 `etf_holdings_raw` 与 `etf_holder_structure`，确认本期定期报告是否已同步齐备；
     - 检查本期是否披露汇金实名前十大表（对比 2026H1 取消实名前十后的制度变化），确认 `src/sync_service.py` 健康提示口径正确；
     - 核查全池 31+ 只 ETF 在东财 `cyrjg` 中的 `reconciled_ok`、`internal_pct` 含义及是否存在联接基金变更，确认 [config/watchlist.yaml](../config/watchlist.yaml) 的 `feeder_verified` 与 `feeder_mode`（`单列 / 明示包含 / 分表`）持续准确（防止无联接 ETF 的员工内部持股被 `database_guard` 双重扣除）。
  2. **巡检标的池与新上市巨无霸宽基 ETF**：
     - 检查全市场近期是否新出现规模巨大、被国家队大额买入的新宽基 ETF（类似当年中证 A500 系列）；
     - 若确需纳入监控池，仅在用户确认后增补至 [config/watchlist.yaml](../config/watchlist.yaml)，并必须同时填齐精确上市交易日 `listed_date`、`exact_index`、`feeder_verified`、`feeder_mode`，随后验证历史截断回放零回归。
  3. **前瞻影子台账只读盲测对账（只打分、不调参）**：
     - 读取 `data/gjdjk.db` 中的 `shadow_evidence_ledger` 与 `input_revision_log`（或调用 `GET /api/shadow-ledger`）：
       - 先按 record_kind 分列 prospective_frozen、late_arrival、revision_audit、prospective_audit。另按 state 拆出 ERROR、INCOMPLETE、UNPROVEN_TIMESTAMP 等缺失原因，单列 ledger_sync 故障。检查首见及记录时刻。历史回放和基线不得计入，原始修订明细与去重审计数不能混用。
       - 核对原账的主判与副核。界面当前重算、事后核验及未知身份都不能作为原始命中。主判原账字段为 frozen_main_verdict。紧邻分界日没有足够后续标签时，记为不可评。
       - 按 [docs/PROSPECTIVE_EVAL_PROTOCOL.md](PROSPECTIVE_EVAL_PROTOCOL.md) 合并事件簇，分别对照本期年报/中报输出只读对账表：**主核（`main_verdict`） vs B1 原冻结 `V` vs B1 月度稳健对照 `rob` vs B2 跨期减持下界**（含精确率、召回率、覆盖度、首报延迟及未知标签 Manski `[T/N, (T+U)/N]` 区间）；
       - 若本期仍无实名前十表，可额外为关键越界标的做一份**只读 C1 险资排除法参考简报**供用户人工阅览（绝不写入生产硬上界）。
     - 向用户清晰汇报是否已接近或达到晋级评估门槛（未达门槛时明确建议继续冻结观察）。
  4. **免费数据源接口体检 & 标记本周期完成**：
     - 检查近半年 `benchmark_daily.volume_unit` 是否稳定维持 `sina_shares`、交易所份额（`sse / szse`）与公告抓取是否出现长期降级或改版；
     - 若有只读汇报完毕且确认无需进一步修改（或修完数据卫生问题并通过全量测试后），调用 POST /api/maintenance/complete 或使用下面的服务入口原子合并完成状态。把示例周期号替换为实际周期。
       ```powershell
       .venv\Scripts\python.exe -c "from src.db import Database; from src.sync_service import SyncService; SyncService(Database()).mark_maintenance_completed('semiannual_review:2027-annual', note='已完成2026年报半年度体检与前瞻盲测对账')"
       ```

---

### 任务 D：`non_integer_split:{code}:{trade_date}` — 突发非整数折算/合份精确比例补录
- **自动弹窗条件**：近 30 个自然日内监控池某 ETF 发生拆合份，且估算 `split_factor` 偏离标准比例（`0.2 / 0.25 / 0.5 / 1.0 / 1.5 / 2.0 / 2.5 / 3.0 / 4.0 / 5.0`）超过 `0.0005`，同时尚未在 `config/watchlist.yaml` 的 `official_split_factors` 中登记。
- **精确执行步骤**：
  1. 查阅该 ETF 基金公司官网 / 巨潮资讯的「基金份额折算/合并实施公告」原件，核对精确折算比例（保留至 8 位小数）与公告发布日 `published_at`。
  2. 在 [config/watchlist.yaml](../config/watchlist.yaml) 的 `official_split_factors` 中新增对应记录。若实际晚于生效日，保留真实披露时点并单列核验，不得前移或伪造公告日期。
  3. 先在临时副本库验证重算 diff，确认仅修正该折算日尾差且无意外漂移后重算 `data/gjdjk.db` 并跑完单测与 E2E。
  4. 登记进 `official_split_factors` 且精确登记满足时点和数值校验后，提醒会自动消警；若核实该次确为普通折算无需登记，则调用 `mark_maintenance_completed('non_integer_split:{code}:{trade_date}', note='已核实无需补录')`。

---

### 消警前检查

非整数折算检查覆盖当天及之前 29 个自然日。登记须有可用正比例和已到披露日。半年度任务的周期年份是维护执行年，年报核验上一年。未执行工作不能仅以关闭弹窗替代完成登记。对有明确完成条件的任务，在 GET /api/maintenance 复读任务状态。提醒按周期与渠道去重，失败可重试。便携用户应在源码项目副本中执行测试，确认配置后再将经核验的配置同步至实际安装目录。

## 三、维护完成后的标准交付模板（输出给用户）

每次完成定期维护后，请按以下 4 项简洁汇报给用户：
1. **本次执行的维护周期与任务 ID**（例如 `holiday_calendar:2027` 或 `semiannual_review:2027-annual`）。
2. **核查发现与实际改动**（列清修改的文件、数据对账摘要、是否发现数据源修订或接口异常）。
3. **前瞻盲测阶段性记分卡**（仅半年度任务：事件簇累计进度、主核 / `V` / `rob` / `floorrob` / B2 对比、是否达到晋级门槛）。
4. **测试与本地状态确认**（单测/E2E 结果、维护周期已标记完成、未自动 `git push`）。
