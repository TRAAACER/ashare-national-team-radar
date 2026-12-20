# GJDJK v4.6.1 前瞻盲测与模型升级预登记协议

> **生效分界日（`provenance_cutover_date`）**：`2026-12-15`（北京时间）  
> **版本范围**：GJDJK `v4.6.1` 及后续演进版本  
> **核心原则**：历史回放与正式前瞻严格分账；主引擎核心库存核、主告警/推送、B2 日频 10%/20% 容差与 B1 原冻结 `V` 阈值均保持不变；任何候选改进必须通过本预登记协议的前瞻样本检验后，方可评审替换。

---

## 1. 历史回放与正式前瞻分账规则

1. **固定历史基线快照（Pre-Cutover Baseline）**
   - 所有早于 `2026-12-15` 的既有数据（日线、净值、份额、基准指数、2025 年报实名锚、2026 中报持有人结构与送审时的 145 条历史回放记录和 1 条基线登记）均归类为历史基线/回放。
   - **禁止补造旧时间戳**：`trade_date < 2026-12-15` 或 `published_at < 2026-12-15` 的存量记录若缺少真实首次到达时间，保持 `first_seen_at IS NULL`，严禁以当前系统时间补填。
   - 正式盲测启动前，对 `< 2026-12-15` 基线表计算确定性 SHA-256 指纹并登记为 `record_kind = 'baseline_snapshot'`，供前瞻首日衔接历史前日份额与既有实名锚。
   - 历史回放台账统一标注为 `record_kind = 'historical_replay'`，绝不混入正式前瞻样本统计。

2. **正式前瞻台账强制要求（`trade_date >= 2026-12-15`）**
   - 所有记录写入只追加表 `shadow_evidence_ledger`（受 SQLite `BEFORE UPDATE` / `BEFORE DELETE` 触发器强制保护）。
   - **多文件清单指纹（`code_hash`）**：涵盖 src 下全部 Python 源文件及实际使用的 watchlist、休市日历、政策种子三份 YAML。便携版通过打包时随附的 _internal/src/source_hashes.json 读取源码摘要。变更指纹不得产生第二条权威记录。
   - **独立交易日历与四态定格门槛**：
     - 由离线 `config/a_share_holidays.yaml` 独立确定 `next_trading_day(T)`，计划最早定格时点为 `earliest_next_close = next_trading_day(T) 15:00:00+08:00`。
     - 区分四态：`INCOMPLETE`（资料待补齐）、`PREVIEW`（实盘预览，当前时刻 `< max(earliest_next_close, data_ready_at)`）、`ELIGIBLE`（达标待入账）、`FROZEN`（台账已定格）。
     - 仅当 `timestamps_proven == True`、`data_ready_at >= T 15:00` 且 `data_ready_at <= earliest_next_close` 时，方可记为 `record_kind = 'prospective_frozen'`。
     - 若数据在 `earliest_next_close` 之后才齐备（`data_ready_at > earliest_next_close`），记为 `record_kind = 'late_arrival'`，不得回写成准时命中。
     - 若到达计划截止时点时数据缺失、无实名锚、基准单位未核验、时间戳未获证或同步异常，必须分别记录 `INCOMPLETE` / `NO_ANCHOR` / `UNIT_NOT_VERIFIED` / `UNPROVEN_TIMESTAMP` / `ERROR`（`record_kind = 'prospective_audit'`）。
   - **输入修订防时间旅行**：
     - 任何已有非空核心字段被上游修改时，保持原 `first_seen_at` 不变，向只追加表 `input_revision_log` 记录 `(observed_at, table_name, record_key, field_name, old_val, new_val, source)`，并更新该行 `last_revised_at`。
     - `data_ready_at` 自动取所有依赖首见时间与 `last_revised_at` 的最大值。
     - 若修订导致已定格观察日的重算结果偏离原定格结论，另行追加 `record_kind = 'revision_audit'`；API 与前端主视图始终展示原定格结论，并单独附挂 `revision_diff`。

   - **执行细则**
     - 观察日与下一收盘日的年份均需有已核实的休市表。暂定、缺年时仅审计，记录 calendar_unverified。不得把暂定日期视为正式证据。盘后行情 15:15 入库缓冲与 T+1 15:00 的定格截止分开执行。
     - 有时间的行情、份额、NAV、必要的历史量窗和报告路径逐项核时。实际录入晚于截止与输入晚到分开报告。对账还应检查 recorded_at、computed_at、published_at、原始字段首见及同步故障，不能仅凭数据齐备或界面 FROZEN 认定准时。
     - revision_audit 的 param_hash 是原算法参数摘要与差异内容的组合去重键。原算法参数摘要位于 payload.model_param_hash。重复差异不会每次巡检都写入。字段变更序列以 input_revision_log 为准。
     - 主判当前重算由 main_verdict_source 标明。原账以 frozen_main_verdict 或不可变原记录为准。未获证的历史全文、灯号和批注不能由当前重算倒推。修订和迟到单列，禁止用后见确认替代当时结论。

3. **并行冻结对照模块（每交易日全量同步入账）**
   - `main_verdict`：主核终判（`verdict_code`、正式方向 `+1/-1/0`、强档标志、31 只 ETF 完整横截面摘要、活跃 `app_settings` 标尺快照）
   - `hs300_corroboration`：B1 主副核 `V`（原冻结参数 `B=0.04805960187702434`、`M=0.43287107501885630`，附带 `watch_reason` 与 `top1_leg_share`）
   - `hs300_corroboration_rob`：B1 月度极值对数 MAD 稳健对照（`B=0.04406237000205922`、`M=0.46623420269020877`，只读并行对照）
   - `hs300_corroboration_floorrob`：B1 60日中位数成交量地板 + 月度稳健对照（`B=0.046507528749619616`、`M=0.42514128817608554`，只读并行对照）
   - `reduction_lower_bound`：B2 跨期减持可验证下界（10% 主规格 / 20% 压力档）

---

## 2. 事件簇去重与可验证静默区间

1. **事件簇分组（Cluster Deduplication）**
   - 评价单位以**独立政策行动及可核验区间**分组，不得将高度相关的单日/单品信号当作独立观测重复计数：
     - 同一政策行动下多只 ETF 的同步申赎、连续多日操作、共享同一实名锚的重叠窗口，或同一事件的重复公告，只能合并计作 **1 个事件簇**。
     - 间隔超过 5 个交易日可用于告警去重，但**不能**自动保证统计独立性；独立性需按政策窗口与披露周期人工/规则复核。
2. **可验证静默区间（Verifiable Quiet Band）**
   - 仅当某评价单元的客观持仓净变动区间 `[L, U]` **整体严格落在 `(-20亿元, +20亿元)` 内**（即 `L > -20` 且 `U < +20`），方可标注为「可验证无大额净变动（静默）」。
   - 该静默标记仅说明期间净变动未达 20 亿元大额门槛，仍不排除期间发生先买后卖或先卖后买的日内/跨日双向操作。
3. **C1 匿名险资边界**
   - 任何基于匿名持仓余额匹配的险资归属推断（如 159629 的国寿/平安条件情景）仅保留为研究敏感性假设，严禁作为生产硬上界、新增实名锚点或向后沿用余额。

---

## 3. 样本量里程碑与单侧 95% 精确率下界

| 治理阶段 | 增持、减持、可验证静默各需独立阶段数 | 阶段用途 |
|---|---:|---|
| 功能核验 | 1 | 检查方向口径、四态门控与时点记录是否符合规范 |
| 研究复盘 | 3（且至少跨越 2 个披露批次） | 排查结构性失败模式、晚到与修订影响 |
| 有限升级评审 | 5 | 评估是否调整副核展示权重或新增提示 |
| 全面替换评审起点 | 10 | 启动配对统计检验与功效评估（不得自动批准替换） |

- **精确率统计直觉约束**：即使各独立阶段完全独立同分布且零误报，连续 `n` 次全命中的单侧 95% 精确率置信下界仅为：
  $$\text{LB}_{95\%}(n) = 0.05^{1/n}$$
  - `n = 10` 全命中时，单侧 95% 下界约 **74.11%**；
  - `n = 29` 全命中时，单侧 95% 下界才达到 **90.19%**。
  - 因此，绝不能仅凭最低里程碑样本量或历史样本内 100% 命中率自动批准替换生产主判断。

---

## 4. 正式升级替换门控（Promotion Gates）

在固定单一验收时点与多重比较规则下，任何候选规则（如 `hs300_corroboration_rob`）须分别与三项基准对比：
1. `main_verdict` 正式方向同向累计
2. `main_verdict` 强档同向累计
3. `hs300_corroboration` 原冻结四基金 `V`

**买卖两端分别验收，且需同时满足以下全部门控**：
1. **精确率点增益**：相对基线精确率提升 **$\ge +5.0$ 个百分点**；
2. **事件簇配对差异显著**：按独立事件簇配对的精确率差值置信下界 **$> 0$**；
3. **召回率不显著退化**：召回率差值置信下界 **$\ge -5.0$ 个百分点**；
4. **首报延迟可控**：首报延迟中位数增加 **$\le +1$ 个交易日**；
5. **稳健性与覆盖单独通过**：覆盖率、重大政策行动漏报与极端行情情景须单独复核通过。

---

## 5. 未知标签的 Manski 识别边界

由于后实名时代部分报告期可能无法对全部报出信号给出确切身份标签，设同一评价期内：
- $T$：获客观披露证据支持的报出数
- $F$：被客观披露证据否定的报出数
- $U$：尚未可辨/仍未知的报出数
- $N = T + F + U$

所有前瞻评估报告必须同时披露以下三项指标（分母为 0 记为不可评 `None`）：
1. **可辨精确率（Identified Precision）**：$\dfrac{T}{T + F}$
2. **识别覆盖率（Identification Coverage）**：$\dfrac{T + F}{N}$
3. **全量 Manski 识别区间（Manski Identification Bounds）**：$\left[\dfrac{T}{N},\ \dfrac{T + U}{N}\right]$

- **逆转保守规则**：Manski 识别区间仅刻画未知标签 $U$ 造成的最坏/最好边界（抽样不确定性另行估计）。若未知项 $U$ 的最不利分配足以使候选方案相对既有主模型的优势逆转，则**保留原判断，不执行替换**。

---

## 6. 离线评估工具映射

上述协议的核心定量计算已在 `scripts/eval_direction_accuracy.py` 中提供只读离线辅助函数（不改变既有回测脚本默认输出）：
- `compute_manski_precision_bounds(t_supported, f_refuted, u_unknown)`
- `compute_one_sided_95_precision_lb(n_all_hits)`
- `is_verifiable_quiet_interval(low_yi, high_yi, band_yi=20.0)`
- `deduplicate_event_clusters(events, gap_days=5)`
- `evaluate_prospective_promotion_gates(candidate_metrics, baseline_metrics)`
- `summarize_prospective_ledger(db_path, cutover_date="2026-12-15")`


### 离线函数的适用范围

- deduplicate_event_clusters 保留传递连接。存在明确核验窗口时传入 window_start、window_end，缺省按锚日至信号日计算重叠。交易日间隔仅供去重。不同方向合并到同一政策行动时，分方向评分需回看 events 明细。
- evaluate_prospective_promotion_gates 的 passed_all_gates 只覆盖一侧、一个基准的六项数值条件。缺 Manski 界、无效数值或精确差额不足五个百分点均不通过。严禁用展示层四舍五入后的值凑门槛。
- 统计输入由评审人按单一预定时点与多重比较规则提供。该函数不计算配对置信区间，不证明事件独立性，也不执行跨批次、三类阶段、三项基准、双方向、漏报和极端情景联合验收。达到单项里程碑不能自动升级。

---

## 7. 四维隔离口径、市场边界与数据卫生诊断规则（v4.6.2 复核补录）

1. **四维问题严格隔离（严禁混评）**
   在复盘报告与前瞻评审中，以下 4 类指标必须分栏单独报告，绝不可互相替代：
   - **维度① 持仓下界收紧（Post-Disclosure Accounting）**：基于披露后总份额、经守恒与占比核验的目标 ETF 自身季报直接联接份额（`target_etf_quarterly`）以及去重北向名义持有（`NORTHBOUND_QUARTERLY`）计算的相对共同实名锚的累计净减持下界（`U_direct_hk = S_report + 0.01 - F_direct - HK`，出现 `F_direct + HK > S_report + 0.01` 物理矛盾时严格 fail-closed 回退 `U_rep` 并标记异常；同季存在 `cyrjg` 时取保守合并上界 `U_final = min(U_struct_direct, U_direct_hk)`，严禁重复扣减联接或在 `U_struct_direct` 上叠加扣减 HK）。金额按终点净值折算，**两个累计下界之差不代表单季方向**；按单一法人/层级独立求得的最坏情形下界具有**非可加性（`non_additive=True`）**，不可相加汇总。任何基于联接公允价值反推或其他公募样本的扣减均属条件情景，不得混入生产主口径。
   - **维度② 与市场同向率（Market Co-Movement Proxy）**：用池外对照 ETF 或大盘净流方向衡量的同向比例，受共同市场冲击与产品权重影响，**不得等同于国家队真实身份命中精确率**。
   - **维度③ 真实身份命中精确率（True-Identity Verifiable Precision）**：仅能以客观实名锚、法定披露与 Manski 识别区间 `[T/N, (T+U)/N]` 评估；缺失身份归属必须记为未知 `U`，严禁视为零交易或错误命中。
   - **维度④ 减少重复提示（Alert De-Duplication / Frequency Reduction）**：如历史探索中的首日保护 + 60% 强度档（`open60`）或 100 亿元门槛（`open100y`）仅刻画提示频次压缩与首报保留，属事后探索观察，**不证明真实身份精确率提升**，不修改生产主判与历史日志筛选。

2. **二级市场竞价 `volume/amount`、大宗交易 `eff_E` 与一级申赎边界**
   - 一级市场净申赎（`share_delta`）与二级市场集中竞价成交量/额（`volume / amount`）及盘后大宗交易（`eff_E` 修正容量）属于不同资金通道：大额机构既可通过一二级套利或直接申赎改变份额，亦可在总份额不变的情况下通过二级竞价/大宗交易完成筹码换手（且须扣减两融/做市等容量占用）。
   - 因此，任何与汇总数据相容的合成持仓路径（witness path）仅证明“存在满足约束的可行路径”，**既不能证明真实交易主体身份，也不得导入生产信号或训练标签**。

3. **拆合份重标与不可能事件诊断规则**
   - **季频评估强制排除折算残差**：离线季频方向评估（`scripts/eval_direction_accuracy.py`、`scripts/eval_v45_is_oos.py`）在汇总季度真值 `q_nt_truth` 与零动作季 `strict_zero_qs` 前，必须统一过滤 `~has_split_in_q`，禁止把拆合份产生的份数跃变混入真实申购/赎回；跨拆合份的日频累计预测份数必须严格按 `V(t) = a(t) * V(t-1) + dH(t)` 递推重标。
   - **不可能事件硬诊断（Fail-Closed）**：出现以下任一情形时必须立即拦截或标记异常，绝不静默采纳：
     - 北向快照返回日期（SSE `tradeDate` 或 HKEX `Shareholding Date`）与目标季末不符；
     - 沪市 SSE 与 HKEX SH 双源同一代码份数冲突（保守剔除，绝不相加）；
     - 季报联接行未通过守恒校验或占比兼容校验 `|100 * closing_shares / S - closing_ratio_pct| > 0.01`；
     - 出现物理矛盾（如 `F_direct + HK > S_report + 0.01`、`U < 0` 或切分日后历史行被补盖未来时间戳）。

4. **前瞻备忘：暂不入码的离线候选规则**
   - 离线研究观察到的 `V + D/V_i >= 15%`（基于沪深 300 副核 `V` 叠加单腿净流占成交量占比门槛）仅在此作为前瞻研究备忘记录，**不写入生产模块或离线评估脚本**；未来须待积累足够独立前瞻事件簇并满足第 3–5 节全部晋级门控后，方可另行立项评审。
