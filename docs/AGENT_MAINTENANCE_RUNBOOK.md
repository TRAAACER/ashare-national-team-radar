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

## 二、5 类标准维护任务清单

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
     - 核查全池 31+ 只 ETF 在东财 `cyrjg` 中的 `reconciled_ok`、`internal_pct` 含义及是否存在联接基金变更，确认 [config/watchlist.yaml](../config/watchlist.yaml) 的 `feeder_verified` 与 `feeder_mode`（`单列 / 明示包含 / 分表`）持续准确（防止无联接 ETF 的员工内部持股被 `database_guard` 双重扣除）；
     - 年报季窗口（4 月）顺手核验上年 Q4 及 4 月下旬当年 Q1 的 31 只 ETF 季报联接 PDF 离线解析（步骤见下方【任务 E】）；每年 1 月下旬 Q4 季报发布后亦可在休市日历维护或按需窗口同步执行【任务 E】。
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

### 任务 E：`quarterly_feeder_pdf:{year}-Q2` / `quarterly_feeder_pdf:{year}-Q3` — 31 只 ETF 季报联接份额离线解析与北向核对
- **自动弹窗窗口**：
  - Q2 季报后：每年 `7 月 25 日 ～ 8 月 15 日`（复核 `{year}-06-30`）；
  - Q3 季报后：每年 `10 月 30 日 ～ 11 月 20 日`（复核 `{year}-09-30`）；
  - Q1 / Q4 季报：合并入每年 4 月【任务 B】与 1 月下旬【任务 A】周期，不另增打扰弹窗（通过 `maint:{cycle_id}` 每季最多弹窗 1 次）。
- **设计红线**：生产主链路 `src/` 保持**严格零 PDF、零 `lxml`、零新增 pip 依赖**；北向季度持仓由 `src/fetchers/northbound.py`（纯 `requests + BeautifulSoup(html.parser)`）在同步时自动增量拉取，目标 ETF 自身季报 PDF 的精确联接份额由离线脚本 `scripts/parse_quarterly_reports_pdf.py`（使用 `.venv` 中的 `pdfplumber`）按季执行。
- **精确执行步骤**：
  1. 备份 `data/gjdjk.db` 至仓库外临时路径。
  2. 运行全池 31 只 ETF 离线季报联接解析并同步至生产库 `etf_aux_events(FEEDER_QUARTERLY)`（强制守恒校验 `opening + purchase - redemption == closing`、精确整数 `closing_shares`、占比兼容校验 `|100 * closing_shares / S - closing_ratio_pct| <= 0.01`，且强制 `validation_eligible=0`、`source='target_etf_quarterly'`）：
     ```powershell
     .\.venv\Scripts\python.exe scripts/parse_quarterly_reports_pdf.py --sync-feeder-only --skip-work-db --feeder-year 2027
     ```
  3. 核验当季北向持仓（`etf_aux_events(event_type='NORTHBOUND_QUARTERLY')`）：确认 SSE 全分页 `tradeDate` 与 HKEX `Shareholding Date` 均精确等于目标季末、沪市双源一致仅计一次、`published_at` 按季末后第 5 个沪深股通交易日核定、历史 `< 2026-12-15` 行保持 `first_seen_at IS NULL`。
  4. 调用 `compute_reduction_bound_post_review` 或访问 `GET /api/holdings`，核查 `direct_feeder_hk_lb_yi`、覆盖只数与 `merged_conservative_lb_yi`（同季有 `cyrjg` 时取 `min(U_struct_direct, U_direct_hk)`，绝不重复扣减联接或在 `U_struct_direct` 上叠加扣减 HK），并确认 5 个冻结前瞻台账模块输出零变更。
  5. 运行回归测试并标记周期完成：
     ```powershell
     .\.venv\Scripts\python.exe -c "from src.db import Database; from src.sync_service import SyncService; SyncService(Database()).mark_maintenance_completed('quarterly_feeder_pdf:2027-Q2', note='已完成31只ETF Q2季报联接PDF解析与北向核对')"
     ```

---

### 附：>50% 绝对控股持有人季报事后审计模板（只读人工复核，严禁回灌日频）

当某 ETF 在最近实名年报/中报中存在单一国家队主体持股占比严格超过 `50%`（即 `hold_shares * 2 > S_anchor`）时，其在紧邻下一季报 §8.1/§9.1「单一投资者 ≥20%」表中具有数学唯一性（任意时刻不可能同时存在两个持股 >50% 的独立投资者，可参照 `560170` 国新投资 `2025-12-31` 861,278,520 份 -> `2026-03-31` 清仓退出的事后核验范例）：
1. **前提校验**：核对 `etf_holdings_raw` 中该主体实名份数 `H_anchor` 满足 `H_anchor * 2 > S_anchor`，且期间无折算/合份（`split_factor == 1.0`）。
2. **唯一期初匹配**：仅接受相邻下一季报中 `opening_shares == H_anchor` 且守恒通过的匿名机构行（严禁跨多期陈旧锚强行匹配，严禁将多账户拆分混同）。
3. **严格事后时点门控**：审计结论的可用日期取 `max(实名报告披露日, 季报披露日)` 后的下一交易日（绝不把季中跌破 20% 线的交易日回溯为当日实盘信号）。
4. **越线区间缓冲**：若记录了跌破 20% 门槛的时间区间 `[d_left, d_right]`，须对日频取整总份额保留保守缓冲（如 `±100` 份及比例容差 `ε`）后再计算区间最小减持量，且结果仅归档于只读复核报告，**严禁回灌生产主引擎或日频 B2/B1 规则**。

---

### 消警前检查

非整数折算检查覆盖当天及之前 29 个自然日。登记须有可用正比例和已到披露日。半年度任务的周期年份是维护执行年，年报核验上一年。未执行工作不能仅以关闭弹窗替代完成登记。对有明确完成条件的任务，在 GET /api/maintenance 复读任务状态。提醒按周期与渠道去重，失败可重试。便携用户应在源码项目副本中执行测试，确认配置后再将经核验的配置同步至实际安装目录。

## 三、维护完成后的标准交付模板（输出给用户）

每次完成定期维护后，请按以下 4 项简洁汇报给用户：
1. **本次执行的维护周期与任务 ID**（例如 `holiday_calendar:2027` 或 `semiannual_review:2027-annual`）。
2. **核查发现与实际改动**（列清修改的文件、数据对账摘要、是否发现数据源修订或接口异常）。
3. **前瞻盲测阶段性记分卡**（仅半年度任务：事件簇累计进度、主核 / `V` / `rob` / `floorrob` / B2 对比、是否达到晋级门槛）。
4. **测试与本地状态确认**（单测/E2E 结果、维护周期已标记完成、未自动 `git push`）。


### 北向日历和离线复验

- [上交所披露规则](https://www.sse.com.cn/services/hkexsc/hgtscsj/hgtzqcysl/)按沪股通开放日计算。每年复核[港交所北向交易日历](https://www.hkex.com.hk/-/media/HKEX-Market/Mutual-Market/Stock-Connect/Reference-Materials/Trading-Hour%2C-Trading-and-Settlement-Calendar/2026-Calendar_pdf_e.pdf)，将已核验季度补入 `src/fetchers/northbound.py` 的 `_CONNECT_PUBLICATIONS`，增加前一天及当日的北京时间边界回归。独立保留 A 股交易日历。
- 2026 年前三季对应披露日为 4 月 10 日、7 月 8 日、10 月 14 日。旧记录保持原貌，复核读入时取较晚下限，披露后下一交易日起才可用。未核实季度用 A 股第 5 个交易日启动轮询，抓取成功后用不早于实际观察日的日期保守记账。不要用轮询日伪造已发布证据。历史补采同样要做响应季末校验。
- 缺失和冲突均不等于零持有。缺报允许后续补齐，明确冲突会将原证据置无效。仅双源重新一致可解除沪市冲突。部分覆盖同一进程 3 小时内不重复自动请求，强制刷新可重试。
- `python scripts/verify_frozen_replay.py --help` 默认针对 2026-12-18 静止快照（1,249 日、`--asof 2026-12-20T15:00:00+08:00`）。先传基线工程根目录、再传变更工程，保持同一数据库文件路径；输出目录必须为新目录；禁止把运行中的 WAL 库拿来直接复制。未来年度扩展快照可在确认样本日期与行数后通过可选参数 `--asof` / `--expected-last-date` / `--expected-days` 显式指定。
- `scripts/eval_v45_is_oos.py` 需要本地存在 v4.4.0 源码提交 8a26565dde4b88ff5111b5bac6de1fa1163e6e4b。无 Git 历史或浅克隆缺失对象时不会自动把当前版本当作对照。
