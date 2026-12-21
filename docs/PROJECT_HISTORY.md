# GJDJK 项目完整演进历史、实证决策与交接档案（`v1.0 → v5.0.1`）

> **本文档定位**：面向后续接手维护的 AI Agent 与开发者，记录 `GJDJK`（`ashare-national-team-radar`，A股国家队宽基 ETF 动向监控雷达）从 `v1.0` 本地雏形到 `v5.0.1` 定稿的**完整事实演进、关键架构决策、量化实证数据、用户授权生产库回填记录、已证伪方案黑名单**以及**云端 GitHub 与本地独占资产映射**。  
> **快速操作红线与模块速查**：请先阅读根目录 [AGENTS.md](../AGENTS.md)。  
> **配套专项文档**：[docs/AGENT_MAINTENANCE_RUNBOOK.md](AGENT_MAINTENANCE_RUNBOOK.md) · [docs/PROSPECTIVE_EVAL_PROTOCOL.md](PROSPECTIVE_EVAL_PROTOCOL.md) · [docs/ALGORITHM_AUDIT_REPORT.md](ALGORITHM_AUDIT_REPORT.md) · [docs/UI_COPY_REVIEW_REPORT.md](UI_COPY_REVIEW_REPORT.md) · [docs/GJDJK_v4.0_SPEC.md](GJDJK_v4.0_SPEC.md)（不可变历史契约）

---

## 1. 全周期版本演进时间线（`v1.0 → v5.0.0`）

### 1.1 早期本地迭代时代（`v1.0 → v3.0`，GitHub 建仓前，保留自原 `PROJECT_HANDOFF.md`）

| 版本 | 核心里程碑与遗留约束 |
|---|---|
| **`v1.0`** | 初版基础框架：FastAPI + SQLite + 沪深交易所 ETF 份额抓取 + 系统托盘常驻（`pystray` / `APScheduler`）。 |
| **`v2.0`** | 确立核心产品形态：**彻底重构为 Win11 零后台架构（0 MB 空闲内存）**，移除系统托盘与常驻调度；新增 `600px` 宽、置顶、必须手动关闭的浅色提醒大卡片；标的池扩展至 **31 只宽基 ETF** 与 **8 大宽基组**（`HS300`、`SZ50`、`ZZ500`、`ZZ1000`、`A500`、`CYB`、`KC50`、`SOE`）自由切换。 |
| **`v3.0`** | 吸收首轮全面审阅并闭环修复 `P0-1 ~ P2-5`：确立严格 `VERIFIED` 数据完备性门控（绝不对未核实盘面猜想弹异动窗）、12 只静态中央汇金核心池 `huijin_core`、严格 PIT（Point-in-Time）底牌查询、数据库原子发布、跨进程同步租约（`sync_leases`）、Outbox 分通道失败重试、独立永久保留 `user_notes`、前端防 XSS 与 CSV 防 Excel 公式注入。 |

---

### 1.2 GitHub 开源与 Win64 便携化（`v3.1.0 → v3.1.1`，2026-11-27）

- **`v3.1.0`**（`ad1c237`..`b122399`，Tag `v3.1.0`）：
  - 新增低位暴涨初判保护、单边大卖“鸽笼底线”（后在 `v4.0` 证伪移除）、Win11 原生免管理员计划任务 `GJDJK_DailyCheck`（初版 `21:30` + `StartWhenAvailable=True`）、4 月/9 月定期报告自动追更与数据源健康预警（`HEALTH_ALERT`）。
  - 落地 Win64 PyInstaller `--onedir` 便携版打包（`scripts/build_release.py`）、GitHub Actions 自动化发布流（`.github/workflows/release.yml`）与 `pytest.ini`（`pythonpath = .`）。
- **`v3.1.1`**（`28cf2b1`，Tag `v3.1.1`）：
  - 将默认盘后定时巡检时间由 `21:30` 调整为 `22:30`（覆盖交易所份额常规公布窗口）。
  - 升级 v4.0 前保存的 249 日完整实盘快照留存于 `data/gjdjk_v311_backup.db`（仍被 `tests/test_v4_spec_verification.py:434` 用于复现核验 `M0_v311`）。

---

### 1.3 底层量化重写与 5 年实证体系（`v4.0.0`，`888a327`，2026-11-28）

全面落地不可变规格书 [docs/GJDJK_v4.0_SPEC.md](GJDJK_v4.0_SPEC.md) 与独立 5 年离线基准库 `data/backtest_5y.db`：
1. **`V4_LOCKED` 守恒库存递推引擎**：彻底废除旧版单日“鸽笼强制卖出”与零匹配静态回退（统一弱通道 `w_zero = 0.005` + `2.5x` 赔率上限）；逐 ETF 逐日严格满足物理守恒 $0 \le L_t \le H_t \le U_t \le S_t$（5 年 33,547 标的日 `0` 违约）；沿 $(m_{\text{buy}}, m_{\text{sell}}) \in \{0.5, 1.0, 2.0\}^2$ 跑完 **9 条完整联合守恒路径**再求和取 `[min, center, max]` 包络。
2. **精确官方 NAV 拆合份与断档隔离**：基于东财 `pingzhongdata`/`lsjz` 计算 $a_t = \frac{\text{NAV}_{t-1}(1+r_t^{\text{nav}})}{\text{NAV}_t}$ 叠加份额同向跳变交叉确认，5 年 15/15 次真实拆合份全命中、`>5%` 现金分红（如 `159922 2024-12-02`）与暴涨日 `0` 误报；缺份额交易日次日标 `gap` 严禁合并多日流量。
3. **严格分层监控池、精确指数与双锚底牌**：
   - 新增 `000010`（上证 180，`dashboard_visible: false`）共 9 条基准指数；31 只 ETF 显式绑定 `exact_index`（`510180 -> 000010`、`560070 -> 932039`、`560170 -> 932038`，严禁跨指数借用对照）；静态 12 核 `huijin_core` 锁定为 `510300/510310/510330/159919`、`510050/510180`、`510500/512500`、`512100/159845/560010/159629`（永不混入 `159915`/`560170`）；动态高证据核心通道 $\mathcal{E}_t^{\text{hi}}$ 采用双阈值滞回（非核心 `>=0.45` 进入 / `<0.35` 退出；静态核心连续 5 日满足 `p_prev < 0.25` 且 PIT `< 0.35` 才暂降、`>=0.35` 立即恢复，空集回退静态 12 核）。
   - 清洁实体分级白名单：`A_HUIJIN` + `B_POLICY` 计入主估算；`B_CANDIDATE`（北京诚旸投资）与 `C_LONGTERM`（社保/养老）仅独立展示归档；彻底删除高误报裸词 `"丰利"`、`"瑞利"`、`"汇金"`。
   - 接入东财 `cyrjg` 作为官方第二锚点（区分 `wide_inst_shares` 与剔联接 `direct_inst_shares`）；PIT 查询去掉 `early break` 兼容乱序修订；断锚冷启动采用拆合份不变比例截顶 `r_0 = min(r_named, (direct_inst_shares / 1e8) / total_shares_yi)`。
4. **无内生性 `t-1` 双锚标尺与固定五维信号灯**：
   - 分母严格取前日总规模 $A_{\text{prev}} = \sum S_{i,t-1} P_{i,t-1}$ + 滚动 120 日 `VERIFIED` 稳健 MAD，默认锁定 **`b_s = 0.65%`（温和线 `0.26%`）**，硬下限 `T_m >= 12亿 / T_s >= max(30亿, 1.85*T_m)`。
   - 五灯恒定权重 `35% / 20% / 15% / 15% / 15%`（永不重归一化），方向感知聚合（反向亮灯扣分，`UNCERTAIN <= 49`）；尾盘 30 分脉冲降级为 0% 权重 12 核 `tail_badge`（门槛收紧至 `bars >= 47 && min_hhmm <= '0935' && max_hhmm >= '1455'`）。
5. **5 年全链路解截断（默认 `1,250` 交易日）与实证成绩**：
   - 8 期双边实名已持仓 MAE 降至 **`65.86亿`**（较 `v3.1.1` `-9.5%`、较 M4 `-18.5%`、较单边 `M5_gpt` `-24.2%`）；
   - `2026H1` 12 核宽/剔联接违约由 M4 的 `67.22 / 160.41亿份` 降至 **`13.27亿份 (2只) / 19.24亿份 (3只)`**（直持违约降 `-88.0%`）；
   - 零匹配噪音治理：`2025-11~12` A500 归因压降至 `+15.97亿`（`-92.3%`），`588000` `2026-11-27` 降至 `-0.20亿`；
   - 关键历史节点全命中：`2024-01-16 (+37.7亿)`、`2025-04-07/08 (+470.4/+986.3亿)`、`2026-04-20 (-74.4亿)`、`2026-07-31 (ROTATION -14.0亿)`、`2026-11-26 (+99.7亿, tail_badge 31.1%)`、`2026-11-27 (+372.4亿)`。

---

### 1.4 双层方向引擎与波段三速化演进（`v4.1.0 → v4.4.0`，2026-11-29 ~ 2026-11-30）

| 版本 & 提交 | 核心演进 | 5 年实证（1,249 核实日）关键变化 |
|---|---|---|
| **`v4.1.0`** (`bd98438`) | 保留 `V4_LOCKED_wcap` 为 Layer 1，新增独立 Layer 2（`src/direction_engine.py`）：17 只精选对照池（`control_etf_daily`，零额外份额请求，多对照覆盖 `20.2% → 84.4%`）未截断自由流通残差 `R_ff`、12 核同步脉冲、5/20 日持续性、`E>=0.15` 散户否决阀、`<5%` 三阶段新通道 `NEW_CHANNEL_CANDIDATE`（捕获首次建仓 `+169.4亿` + 低基数 `+41.5亿`，A500 年末误报 `0.0亿`）、924 狂热日标 `CONFLICT`；修复 `STRUCT_ONLY` 退出锁死并拆出实名/结构双时钟；接入证监会/国新/诚通官方事件源 + `policy_events_seed.yaml`、东财 `gmbd` 季频抵消率 `K/C`、`etf_aux_events`（JJGG `REPORT_PUB` / `HALT_SPLIT` / `OUT_OF_POOL_RADAR` / `FEEDER_QUARTERLY`）；新增 `<2 MB` 冻结 CI 夹具 `tests/fixtures/backtest_fixture.db` 与 `requirements-lock.txt`；完成中金所期指/两融 251 日消融（证实不入生产）。 | 63/63 测试全绿；924 狂热日单边买入拦截 `100%`。 |
| **`v4.1.1`** (`df79627`) | 确立 Layer 2 **统一终判契约 `decision`（单一真源）**；`CONFLICT` 严格优先且不被官宣短窗覆盖；补齐七态证据等级（新增 `INSUFFICIENT_EVIDENCE` / `NO_SIGNAL`，消除 543 个平静日误标 `HIGH_EVIDENCE_CORE`）；官方事件新增 `A_BROAD / SOE_THEME / HK_THEME` 范围与方向校验（拆分 `2025-04-07` 国新已执行与 `04-08` 800 亿计划，`2024-06-19` 港股主题不再误标 `OFFICIAL_CONFIRMED`）；`control_etf_daily` 强制相邻交易日连续性且移除 `p_nav=1.0` 兜底；12 核跨宽基组去重；上线 `scripts/eval_direction_accuracy.py` 季报实名归属链回测。 | 解决终判口径分裂；建立统一季频实名对账框架。 |
| **`v4.2.0`** (`d4376e6`) | 新增严格因果 PIT 多日波段状态机 `WaveRegimeTracker` 与防隔日翻脸滞回（`WAVE_PULLBACK`、`ISOLATED_FLOW`、5日优先/10日兜底 + 5日冷却）。 | 隔日直接反转 `42 → 0` 次；5 日内反转 `91 → 10`（`-89%`）；季频买盘代理精确率 `49.18% → 56.16%`；救市召回 `21/21 (100%)`。 |
| **`v4.3.0`** (`30aa883`) | 升级为**双速架构**：滚动 5 日周度波段（`±1.8×T_s`）+ 单日极端突击/官宣急报（`±2.0×T_s`）；`autostart.py` 收紧为**周一至周五 22:30** 巡检。 | 季频买盘代理精确率 `56.16% → 68.82%`；`2021–2025` 假卖出 `98 → 30`；`2022H2` 假买入 `24 → 8`；隔日反转 `0`。 |
| **`v4.4.0`** (`8a26565`) | 升级为**三速统一窗口内核（`evaluate_window_slots` + 固定交易日历槽位）**：1日急报（`±2.0×T_s`）+ 5日主判断（`±2.5×T_s`）+ 10日中期趋势确认（`±3.5×T_s`）。修复 4 类窗口语义缺陷（缺数不借老日、`CONFLICT` 跨日记忆不污染后续窗口、真解耦当日 `T_m` + 新波段当日同向防滑出 + 2日降温滞回、9 情景同路径先累加 + `R_ff` 80% 覆盖校验）；通知默认按波段状态变更去重（`ep:{id}:{transition}` / `{d}:FLASH`）。 | 5 年总弹窗 `243 → 71` 次（月均 ~1.1 次）；零动作季误报波段腰斩 `22 → 11` 次；非重叠波段 `52 → 32`；6 大固定外部历史拐点 **`6/6`** 0~1 日命中；`2026H1` 纯 5 日误买波段 `0` 次；93/93 测试全绿。 |

---

### 1.5 反过拟合审计、界面自然化与前瞻盲测底座（`v4.5.0 → v4.6.2`，2026-12-02 ~ 2026-12-20）

- **`v4.5.0`**（`b29c29e`..`9d79d64`，Tag `v4.5.0`，2026-12-02）：
  - **M1 反过拟合算法与数据源修复**（详证见 [docs/ALGORITHM_AUDIT_REPORT.md](ALGORITHM_AUDIT_REPORT.md)）：
    - **F1**：修复波段内反向日路由漏洞与 `WAVE_COOLING_WATCH` 下 `ROTATION` 保护，全 5 年反向日误标 `BUY/SELL` 由 `45 → 0`（IS `33→0`、OOS 2025 `4→0`、OOS 2026 `8→0`）；
    - **F2**：治理对照池僵尸零流稀释（`510390/515310/159982` 零流率 `55%~76%`），采用因果前 20 日零流率代数平衡降权 `w_zz = 0.35 ∈ (1/3, 2/5)`，守住 `2024-08-05`（`R_ff=+91.1亿`）同时削减 `2023-02-07` 假负残差 `-72.0%`；
    - **F3**：新增 `V45_PROD_SPEC`（完整保留 `V4_LOCKED_BASE_SPEC` 兼容）与逐路径因果狂热浮筹缓冲 `r_hot`，彻底消除 924 狂热 `+292.1亿份` 幻影库存与 `2024Q4` `12d → 0d` 假卖出，全样本与 `V4_LOCKED` 相关性 `0.9985`、`0` 守恒违约；
    - **F4**：波段入场防抖（`b4_no_slot0`、`same_active_5d >= 2`）拦截 `4/4` 伪入场，强制 `R_ff` 符号一致性消除 `5 → 0` 例负 `R_ff` 假高证据；
    - **F5**：修正第 5 灯分支优先级（消除全库 `78 → 0` 天高低位自相矛盾）与巨潮 CNINFO 升级 HTTPS + `pageSize=50, 1..10` 翻页去重。
  - **M2 界面信息精简与文案自然化**（详证见 [docs/UI_COPY_REVIEW_REPORT.md](UI_COPY_REVIEW_REPORT.md)）：12/12 E2E 评审全过，清除全站内部枚举码与学术黑话，五灯默认折叠字数降 `70.1%–71.8%`、设置提示降 `50.5%`、口径弹窗降 `60.9%`，31-ETF 表默认 7 列并修正表头为 `所属指数`。
- **`v4.6.1`**（含 v4.6.0 审计落地，`7a7cebf`，Tag `v4.6.1`，2026-12-15）：
  - **零回灌只读交叉验证副核**（`src/sidecar_evidence.py`，`SIDECAR_VERSION="v4.6.1"`）：并列引入 **B1 沪深 300 四管理人双条件协同**（主冻结 `V` + 并行对照 `rob`、`floorrob`）与 **B2 跨期减持可验证下界**（10% 主规格 / 20% 压力档），绝不改动主核与主推送。
  - **防自欺前瞻盲测底座**（[docs/PROSPECTIVE_EVAL_PROTOCOL.md](PROSPECTIVE_EVAL_PROTOCOL.md)）：确立前瞻分界日 `PROVENANCE_CUTOVER_DATE = "2026-12-15"`、离线确定性日历 `config/a_share_holidays.yaml` + `src/trading_calendar.py`、只追加台账 `shadow_evidence_ledger` 与输入修订日志 `input_revision_log`（受 **4 个 SQLite 不可变触发器**保护）、基线指纹 `67511d66303a34b7...`、四态定格（`INCOMPLETE / PREVIEW / ELIGIBLE / FROZEN`）、多文件清单 `code_hash` 与 5 个冻结模块 `param_hash`。
  - **全栈模块化重构与定期维护提醒**：将巨型单文件拆分为 `analysis_{inputs,primitives,reporting}.py`、`api_{dashboard,export,freeze,holdings,http}.py`、`db_{inputs,schema}.py`、`web/{client,holdings,journal,settings,sidecar}.js`；新增 `src/maintenance.py`、[docs/AGENT_MAINTENANCE_RUNBOOK.md](AGENT_MAINTENANCE_RUNBOOK.md) 与 `src/release_check.py`。
- **`v4.6.2`**（`e3a070c`..`60d765f`，Tag `v4.6.2`，2026-12-20）：
  - 核验 2027 年官方 A 股休市日历并补录暂定 2028 年（`config/a_share_holidays.yaml`）；
  - 消除尾盘/成交量/`fhsp`/`gmbd` 跨源伪修订并幂等清理历史陈旧 `last_revised_at`（`tests/test_v461_pseudo_revision_fixes.py`）。

---

### 1.6 V5.0.0 独立复核、全栈工程加固与定稿（Tag `v5.0.0`，2026-12-21 正式发布）

V5.0.0 在严格遵循「**核心量化算法与 5 个冻结前瞻模块零改动、生产库零污染、真机实网实测**」的前提下，完成相对 `60d765f` 共 **76 个 Git 追踪文件变更**（`50` 修改 + `25` 新增 + `1` 删除；剔除本轮新增/移除的 3 个交接文档 `AGENTS.md`、`docs/PROJECT_HISTORY.md`、`PROJECT_HANDOFF.md` 后，工程/配置/测试/文档共 **73 个文件**：`50` 修改 + `23` 新增）的系统性整合与 8 项独立审查精修，确立双轨版本边界（应用 **`v5.0.0`** / 冻结引擎与台账 **`v4.6.1`**），代码清单指纹 **`code_hash = fc5fb944cce90bc7`**。

#### 维度 A：披露后核算、零 PDF 北向采集与评估加固（A1–A7）
- **A1 纯数值披露核验（`src/disclosure_checks.py` + `compute_reduction_bound_post_review`）**：零网络、零存储、零 PDF 依赖；强制 `direct_shares()` 核对精确整数 `closing_shares`、`conservation_ok`、`ratio_check_ok` 与 `report_end_shares` 占比；严控 `F_direct + HK <= S_report + 0.01`，同季存在 `cyrjg` 时取 `min(U_struct_direct, U_direct_hk)`（严禁重复扣减联接或在 `U_struct_direct` 上叠加扣减 HK）。相对 `60d765f`，`src/sidecar_evidence.py` 仅新增披露后展示所需的 `_extract_aux_payload` 及 `_index_pit_holdings_rows` / `_resolve_pit_anchor_for_date` 只读主体元数据（供 `entity_breakdown`），5 个冻结核心模块计算逻辑未受影响；定稿阶段抽离 `disclosure_checks.py` 并重构 `compute_reduction_bound_post_review` 时，其余全文件 AST SHA-256 保持 `7ead7cee824f748674e3921236ca82c17fd2d32aa4d7e8377c724bfd8a9e3246` 零变动。
- **A2 离线 31 只联接 PDF 解析修复（`scripts/parse_quarterly_reports_pdf.py`）**：修复 `510330` 2026Q1 页脚页码拼接与 `560070` 2026Q2 跨页空列识别失败；严格 `parse_method == 'pdfplumber'` 门禁；`src/` AST 扫描保持 **0** PDF/`lxml` 导入。
- **A3 历史 7 季度弱证据双轨处理**：运行时 `direct_shares()` 坚持 Option A Fail-Closed 拒收仅含 4 位小数的弱记录；离线实证并经用户授权落地 65 条 CSRC 官方 PDF 精确回填（见第 2 节）。
- **A4 零 PDF 北向季度持仓采集（`src/fetchers/northbound.py` + `src/northbound_sync.py`）**：引入 `_CONNECT_PUBLICATIONS`（`2026-03-31 → 04-10`、`06-30 → 07-08`、`09-30 → 10-14`）、`NorthboundBatch` 显式分离冲突与缺失、`merge_batch` 禁止单源覆写双源、SSE 分页守恒与 `SSLError` 立即失败。**真实联网实测通过**：2026Q1/Q2/Q3 覆盖 `30 / 29 / 29` 只 ETF、`0` 冲突，2026Q2 深市 11 只精确份数与总市值 **`16.5926 亿元`** 逐只零偏差，港股休市日（`04/03`、`04/06`、`04/07`、`07/01`）探测吻合。
- **A5 评估基线防浅克隆漂移（`scripts/eval_v45_is_oos.py`）**：硬锁定 `PRE_M1_COMMIT = 8a26565dde4b88ff5111b5bac6de1fa1163e6e4b`，实测 `corr_v45_vs_v4_locked_post_202204 = 0.99851`、`conservation_violations = 0`、`fixed_external_events_hit = 6/6`。
- **A6 政策种子补全（`config/policy_events_seed.yaml`）**：保留独立种子 `seed:2025-04-08:cct_etf`（与同日诚通 1000 亿计划分离）；对照实测 5 个冻结模块全历史序列 `0` 差异。
- **A7 冻结双路径回放审计工具（`scripts/verify_frozen_replay.py`）**：在隔离副本上比对 `stored` 与 `rebuilt` 双路径，支持默认严格基线（`--asof=2026-12-20T15:00:00+08:00`, `1,249` 日至 `2026-12-18`）与可选 CLI 扩展。实测相对基线（`code_hash=78cf2fd52f47feb0 → fc5fb944cce90bc7`）**5 模块 × 6,587 个模块-日期输出、1,249 个日志日及 5,263 条台账候选记录业务字段 `0` 差异**。

#### 维度 B：桌面端、存储、同步、安全与打包全栈加固（B1–B10）
- **B1 桌面运行时（`src/desktop_runtime.py` 等）**：OS 文件锁 `desktop.lock`、预绑定监听器（`SO_EXCLUSIVEADDRUSE`，桌面端口降级 vs `--server-only` 严报错）、`drain_service` 优雅排空、64 位 `HWND` 窗口唤起、独立 Edge profile、弹窗 512 KiB/NaN 校验、原子图标写入。
- **B2 任务计划程序（`src/autostart.py`、`.bat`、`.vbs`）**：改用 PowerShell `-EncodedCommand`（UTF-16LE + `Stop`）彻底兼容中文/空格/单引号路径；使用隔离任务 `GJDJK_DailyCheck_Test` 实测启/改/删，正式任务 `GJDJK_DailyCheck` 零碰触。
- **B3 API 安全与性能（`src/api_http.py`, `src/api_queries.py`, `src/server.py`, `src/api_*.py`）**：`PUBLIC_FIELDS` 白名单脱敏、CSP `script-src 'self'`、1 MiB 流式请求体限制、`415`/`503 Retry-After: 1`、`Origin`/`Sec-Fetch-Site` 检查；`read_snapshot()` 统一读视图；`/api/status?brief=true` 轻轮询；移除 2000 行导出截断。
- **B4 存储运行时（`src/db_runtime.py`, `src/db*.py`）**：`read_snapshot()`（`?mode=ro` + `query_only=ON` + `BEGIN`）、`initialize=True` 才协商 WAL、每次写入双重核验 `SyncLease`、`stage_settings` 原子发布、3 个安全索引；独立精修 `db_runtime.py:165` 使用 `Path.resolve()` 防止 Windows 8.3 短路径误判。
- **B5 同步作业与健康快照（`src/sync_health.py`, `src/sync_jobs.py`, `src/sync_runtime.py`）**：轻量日期聚合 `HealthSnapshot` 替代全量持仓指纹；原子 `SyncJobs`；分离单次 `_job_cancel` 与永久 `_stop_requested`；北向季度补采独立冷却与退避；公告重试限定原失败通道。
- **B6 采集器与通知（`src/fetchers/_ak_runtime.py`, `notifier.py`, `config.py`）**：AKShare 串行超时中断；深市 14 天跨分片窗口保留；Webhook 64 KiB 响应上限与错误脱敏；冻结版 `WEB_DIR = BUNDLE_DIR / "web"`、按字节缓存 `watchlist.yaml`。
- **B7 前端生命周期与无障碍（`web/ui.js`, `web/*.js`, `web/index.html`, `web/styles.css`）**：`visibilitychange`/`pagehide` 生命周期控制、单轮 `/api/status?brief=true` 轮询退避、`inert` 焦点环、`apiSend` 120s 不重发；完整保留原件 `web/vendor/echarts.min.js`。
- **B8 封存完整性与 CI 修复（`src/release_integrity.py`, `src/release_check.py`, `scripts/build_release.py`, `.github/workflows/release.yml`）**：
  - 独立修复 `.github/workflows/release.yml:172` Windows MSYS2 `sha256sum --text` 兼容问题；
  - Gate 2 独立挑战者探针 1 捕获 `verify_installed()` 未反向扫盘漏洞，随即加固：反向扫描 `_internal/` 拒收未声明文件、拒收 `root`/`config/`/`docs/`/`_internal/` 符号链接与目录联接、拒收根目录与 `config/` 等非隔离目录中的 `_PRIVATE` 文件（`.db`/`.sqlite`/`.env`/`alert_*.json`），并新增 5 组边界单测（20/20 通过）。
- **B9 测试隔离加固（`tests/conftest.py` + 8 个新单测模块 + `tests/e2e/test_ui_resilience.py`）**：全局 `offline_http` 自动阻断非回环外联；独立修复 `tests/test_v462_post_review_tightening.py:638` 改为先 `mode=ro` `.backup()` 到 `tmp_path`，杜绝 `pytest` 触碰或锁住正式库 `data/gjdjk.db`。
- **B10 拒绝外部包脏资产**：明确拒绝合入外部交付包中的 `review_diagnostics/` 与哈希不一致的 `backtest_fixture.db`（`091850c9...`），保留 Git HEAD 原件 `cce73c61...` 与 `web/vendor/echarts.min.js`。

#### V5.0.0 全量验收与性能对比（2026-12-20 定稿实测）
- **自动化门禁**：`compileall` 0 错、`node --check` 7/7 通过、`--preflight` (`code_hash=fc5fb944cce90bc7 src=44 web=10 locked=58`) 与 `--self-test` 通过、干净虚拟环境 59 包 `pip check` 通过；离线单测 **416 passed, 1 skipped**（Windows 下合法跳过 `test_review_db.py:108` POSIX `os.kill`）、浏览器与 API E2E **138 passed**；中文+空格目录便携版 EXE（`ashare-national-team-radar-v5.0.0-win64.zip`，`74,776,578` 字节，SHA-256 `0025cf94342a5163d3209732a532ad012debf83d61d691dc3a34f0f16c72d8d9`）、本地模拟 Webhook 与隔离计划任务全部通过。
- **关键性能提升（相对 v4.6.2 基线）**：
  - HTTP 服务冷启动：`1.2574s → 0.4929s`（**-60.8%**，便携 EXE `0.9689s`）
  - `/api/status?brief=true`：**`7.34ms`**（源码）/ **`9.05ms`**（EXE），较旧 `/api/status`（`675.72ms`）提速 **92 倍**（`SyncService.get_status()` `6.49ms`）
  - `/api/dashboard?days=60`：`105.78ms → 64.86ms`（**-38.7%**，EXE `40.96ms`）
  - `/api/dashboard?days=250`：`165.67ms → 85.52ms`（**-48.4%**）
  - `/api/holdings`：`489.22ms → 443.67ms`；`/api/shadow-ledger`：`22.19ms → 12.08ms`；`recompute_all`（1,249 日）：`~7.0s`（无退化）。

---

### 1.7 V5.0.1 披露后核算、通知可靠性与跨端一致性加固（Tag `v5.0.1`，2026-12-21）

针对外部对 GitHub `v5.0.0`（`dccc874`）的独立边界复核（6 个复现用例全部在本机精准复现，且冻结日频 5 模块 6,587 条输出 0 差异、官方便携包 972 项清单 0 偏差），在不触碰任何冻结算法文件（`analyzer.py`、`analysis_primitives.py`、`direction_engine.py`、`analysis_inputs.py`、`trading_calendar.py`、`sidecar_evidence.py` 全部零改动）的前提下，落地 **6 项边界修复 + 3 项工程加固**并新增回归套件 `tests/test_v501_review_fixes.py`：

1. **沪市北向首次即冲突持久化（`src/northbound_sync.py` + `src/fetchers/northbound.py`）**：空库首次抓取即出现 SSE/HKEX 冲突时持久化 `source_agreement=False, conflict_invalidated=True` 占位记录（不以 0 代替缺失），重启后单源无法误解除冲突，必须等双源重归一致才可恢复。
2. **未核定披露日季度跨日补齐双源保资格（`src/northbound_sync.py`）**：针对 `2026Q4+` 尚未收录官方披露日的未来季度，补齐第二源/更正份额/冲突恢复时保留首次有效观察日 `published_at`（防止把 `published_at` 推迟至 `first_seen_at` 之后导致 `report_ready` 判废），第二源到达时刻继续由 `last_revised_at` 严格门控、绝不倒填至首日。
3. **联接导入与运行时占比严格 Fail-Closed（`scripts/parse_quarterly_reports_pdf.py` + `src/disclosure_checks.py`）**：`build_feeder_events_from_rows` 严禁将缺失 `parse_method` 默认为 `pdfplumber` 或缺失 `report_end_shares` 放行；`direct_shares()` 强制要求 `ratio_check_ok is True`、同季 `report_end_shares` 与 `closing_ratio_pct` 均存在且重算误差 `<= 0.01%`。
4. **公告入库与 Outbox 任务同事务原子化（`src/db_schema.py`、`src/db_runtime.py`、`src/db.py`、`src/sync_service.py`）**：`notification_outbox` 幂等增补 `meta_json`；`_sync_announcements` 在同一 `BEGIN IMMEDIATE` 事务内完成 `upsert_announcements`、`mark_announcements_notified` 与预写入 `pending` 态 Outbox 任务，杜绝入库后发送前崩溃导致的永久漏发。
5. **公告合并摘要按批次单任务重试（`src/sync_service.py`）**：多条新鲜公告合并为 1 份摘要时按批次生成唯一 `ann_batch:{hash}` Outbox 任务（在 `meta_json` 记录关联 `ann_ids`），通道临时失败后重试仅发 1 份原始摘要且仅重试失败通道，根治多条公告重试刷屏 N 遍问题。
6. **并发标尺修改按已提交快照判差异（`src/server.py`）**：`save_settings` 改为经 `db.read_snapshot()` 读取已提交配置判定 `scale_mutated`，防止并发标尺写入把另一请求未提交的 `pending.patch["scale_bs_pct"]` 误判为现值而提前返回 `200`（并发冲突严格返回 `409`，不阻塞无关通知偏好）。
7. **北向纯说明字段改名零伪修订（`src/northbound_sync.py`）**：`merge_batch` 仅比对北向核算语义字段（`quarter_end`/`shares`/`nominee`/`sources`/`source_agreement`/`conflict*`），避免 `published_at_rule` 等纯标签调整触发 `input_revision_log` 伪修订。
8. **便携版换目录升级计划任务检测与自动重绑（`src/autostart.py`、`src/server.py`、`web/settings.js`）**：`get_autostart_info()` 同步核对已注册任务的程序/参数/工作目录是否匹配当前目录（`matches_current_dir` / `registered_workdir`）；设置页显式提示旧目录，保存启用时自动重绑至当前目录（已通过隔离 Windows 任务实机验证）。
9. **`.gitattributes` 统一三端 `code_hash`**：新增 `.gitattributes` 强制全仓代码/配置/文档统一 LF（`*.bat` 保持 CRLF、`web/vendor/echarts.min.js` 及二进制锁 binary），消除本机源码、GitHub 源码与 Windows CI 便携版 ZIP 之间的换行差异，统一指纹为 **`code_hash = 3e8894eda2bac6ea`**（历史 `v5.0.0` 三端指纹：`fc5fb944cce90bc7` / LF `b91ec9cb4734e8ee` / ZIP CRLF `e164038331f9ec2a`）。

---

## 2. 用户授权生产库操作记录：65 条 `FEEDER_QUARTERLY`（`2021Q1–2024Q1`）官方原件精确回填

- **执行日期**：`2026-12-20`（经用户明确授权范围 B 后执行）
- **背景**：V5.0.0 `direct_shares()` 严格拒收仅含 4 位小数 `*_shares_yi` 的历史弱记录，导致 `2022Q2–2024Q1` 共 7 个季度（32 条）的披露后联接收紧下界回退为 `None`；同期 `2021Q1–2024Q1` 全部 65 条历史记录（涉及 **6 只 ETF**：`159919`、`510180`、`510310`、`510330`、`510500`、`512500`，覆盖 **13 个季度** `2021-03-31`..`2024-03-31`）在 `data/backtest_5y.db` 的 `etf_quarterly_large_holders` 中已存有 `pdfplumber` 精确整数联接份额。
- **操作前完整备份（保留于试用期）**：
  - 现存路径：**`data/backups/gjdjk_pre_65row_backfill_20261220.db`**（`70,803,456` 字节，由原 `release_v5.0.0/backups/` 迁入；经 `sqlite3.Connection.backup()` 生成的独立备份文件 SHA-256 为 `63b428be550c2564846dbf7c2878e10824463b47c3e3f60a325120f4c8cb1f8f`，对应原 WAL 生产库回填前文件 SHA-256 `39fbdde0a3658d373df47f1b1ca724a81beb661bc0e44c726be09daa91c1d71e`）。
- **官方原件校验与原子写入**：
  - 从证监会（CSRC）官网拉取全部 **65 份**原版季报 PDF 提取精确整数期末总份额 `report_end_shares`，与 `backtest_5y.db` 精确整数联接份额交叉核验，最大占比偏差仅 **`0.004978%`**（严格落于两位小数自然舍入半位 `0.005%` 以内）；
  - 通过 `scripts/parse_quarterly_reports_pdf.py` 内置 `_sync_feeder_events_to_prod_db` 历史精度补足路径单事务原子写入：`writes = 0, pre_cutover_enriched = 65`，二次幂等重跑 `writes = 0, enrich = 0`；
  - 全部 65 条记录严格保持 `first_seen_at IS NULL, last_revised_at IS NULL`（零伪造前瞻时间戳）。
- **零回归与定量验证结果**：
  - 回填并 `PRAGMA wal_checkpoint(TRUNCATE)` 后 `PRAGMA integrity_check = ['ok']`（当时 SHA-256 `0b7b794acf8a984c7a9183a58335230b2c5825b0962b26016494c7858bf9863a`；随后用户正常启动应用后自然推进）；
  - `shadow_evidence_ledger`（166 行）、`input_revision_log`（回填时 2,144 行）、4 个不可变触发器 100% 零变动；
  - 5 个冻结模块双路径回放 `stored.csv` / `rebuilt.csv` 与回填前**逐字节一致**（SHA-256 `1ca4b649db62ffe27e8146c0255feb42534c303075ebcc89d3e40d210b939062`，`0` 差异）；50 项披露与防回归单测全过；
  - `2026Q1–Q3` 披露后核算零变化（保守合并下界 `merged_conservative_lb_yi` 为 `4222.01` / `13250.71` / `8331.45` 亿元，其中 `2026Q2` `direct_feeder_hk_lb_yi = 11387.67`、`struct_direct_lb_yi = 13250.71`，三季 `direct_feeder_hk_anomalies = []`）；受影响的 7 个历史季度恢复精确联接收紧下界（全部 `direct_feeder_hk_anomalies = []`）：

| 季度 | 季报净申赎下界 `report_net_lb_yi` | 回填前 `direct_feeder_hk_lb_yi` | 回填后 `direct_feeder_hk_lb_yi`（覆盖联接只数） |
|---|---:|---:|---:|
| `2022-06-30` | `-2249.28` | `None` | **`-1871.53`**（5 只） |
| `2022-09-30` | `-2796.76` | `None` | **`-2452.27`**（5 只） |
| `2022-12-31` | `-3753.91` | `None` | **`-3386.85`**（5 只） |
| `2023-03-31` | `-3668.13` | `None` | **`-3262.04`**（5 只） |
| `2023-09-30` | `-5473.37` | `None` | **`-5130.32`**（4 只） |
| `2023-12-31` | `-5883.07` | `None` | **`-5551.98`**（4 只） |
| `2024-03-31` | `-9655.95` | `None` | **`-9317.49`**（4 只） |

> **附注（2026-12-20 23:48:58 首次实盘启动同步观测记录）**：用户在 V5.0.0 定稿后首次打开应用（`sync_runs.id=117`）触发 `2026-09-30` 北向刷新，因 `src/fetchers/northbound.py` 将纯说明字段 `published_at_rule` 由旧版 `"t_plus_5_trading_days"` 规范为 `"connect_day_5"`（全部 29 只 ETF 的整数 `shares`、`published_at='2026-10-14'` 与 `sources` 均 100% 相同），`src/northbound_sync.py:46` 按完整字典相等判为变更，从而向 `input_revision_log` 写入 29 条 `payload_json` 元数据修订（总行数 `2,144 → 2,173`）并将该 29 行 `last_revised_at` 置为 `2026-12-20T23:48:58+08:00`。此为无数值变化的元数据升级痕迹（严禁手动删改 `input_revision_log`）：实盘 `/api/holdings` 传入当前 `asof=now_bj`（`>= 2026-12-21`）已正常显示 `29` 只 / `8331.45 亿元`，而未传 `asof` 的离网单测 `test_v462_post_review_tightening.py:610` 在 `etf_daily` 尚未收录 `2026-12-21` 交易日前会暂时回退为 `0` 只 / `8291.05 亿元`，待 `2026-12-21` 收盘同步后自动恢复。

---

## 3. 已证伪 / 明确拒绝方案台账（DO NOT REPEAT）

以下方案均已通过 5 年实证、样本外消融或架构审阅明确否定。**后续任何 AI 严禁在未满足前置协议的情况下重复尝试**：

| # | 曾提出/尝试的方案 | 否定版本 | 证伪依据与量化后果 |
|---|---|---|---|
| 1 | 系统托盘 + 后台常驻进程（`pystray` / `APScheduler`） | `v2.0` | 违背用户“零后台常驻、0 MB 空闲内存”硬红线；统一由 Win11 任务计划程序唤醒退出。 |
| 2 | 单日“鸽笼强制卖出”与零匹配静态回退 | `v4.0` | 引发大量假卖出与无国家队持仓标的噪音；废除后 `2025-11~12` A500 误归因降 `-92.3%` 至 `+15.97亿`。 |
| 3 | 收盘折溢价因子（`prem_mode`） | `v4.0`/`v4.5` | 5 年 `5,363` 配对胜率仅 **`46.9% < 50%`**（5/6 阶段 `<50%`），恶化 OOS 2025 误差（`754.0 → 760.4亿`），属反指标。 |
| 4 | 机械式中金所期指基差（`IF <= -0.8% / IC <= -1.2%`）与两融暴增规则 | `v4.1`/`v4.5` | `phase4_exclusionary_ablation.json`（251 日）：基差规则误杀 **`7/9` 个真实救市日**（真救市均发生在恐慌深贴水日，中位 `IF=-1.183%`/`IC=-2.387%`）；两融规则误伤 `2023-10-23` 汇金救市首日，且现有 `R_ff` 已 100% 拦截 924 狂热。 |
| 5 | 每日抓取交易所 PCF 清单 XML/PDF | `v4.0` | `SPEC §2.3` 实证：申赎上限远高于单日真实流量，无约束增益且解析脆弱。 |
| 6 | 调低 `m_sell=0.5` 或微调 `k_eff` 压平 `2025H2` 账面漂移 | `v4.5` | `M4_sell05` 消融严重摧毁 `OOS 2026H1` 减持识别（核心违约暴增 **`8.7x ~ 11.9x`**，`sell_Rec_pct 53.8% → 38.5%`）；且生产端 `2025H2` 已实现 `0` 假卖出。 |
| 7 | 对照池硬删除零流 ETF 或无界 AUM / `log(AUM)` 加权 | `v4.5` | 硬删令 `510360` 异常值在 `2024-08-05` 将 `R_ff` 劫持翻负（`+91.1 → -499.6亿`）；无界 AUM 使 `2024-10-08` `R_ff` 翻正（`-339.2 → +242.9亿`）破坏 924 拦截。已用代数平衡 `w_zz=0.35` 闭环解决。 |
| 8 | 将 `gmbd` 总申赎或 `FEEDER_QUARTERLY` 联接季报融入日频 Layer 1/2 | `v4.5` | 存在 `20~27` 天静态 PIT 滞后、无国家队主体归属且仅部分覆盖；保留于底牌与披露后核算，严禁入日频主核。 |
| 9 | 强行抬高 `weekly_wave_mult > 2.5` 以抹去 `SELL:2026-11-13` | `v4.5` | `2026-11-12..13` 为 `-186.5亿` 真实连续大流出，抬高阈值会延迟 `2026-06-16` 与 `2021-12-10` 真实确认，属事后过拟合。 |
| 10 | C1 匿名险资排除法（如 `159629` 国寿/平安）计入生产硬上界或实名锚 | `v4.6.1` | 匿名余额匹配非确定实名身份；仅允许半年度只读人工参考，绝不自动扣减上界或向后沿用。 |
| 11 | 在生产主链路 `src/` 中引入 `pdfplumber`/`fitz`/`pypdf`/`lxml` | `v4.6.2`/`v5.0` | 破坏轻量化与便携版稳定性；受 AST 测试强禁（0 导入），PDF 解析严格隔离在 `scripts/`。 |
| 12 | 运行时从 4 位小数 `*_shares_yi` 倒推精确联接整数份额 | `v5.0.0` | 存在舍入放大风险；`direct_shares()` 永远保持 Fail-Closed，历史补精度只能离线走官方 CSRC PDF。 |
| 13 | 在 `cyrjg` 的 `U_struct_direct` 上再叠扣北向 `HK`，或重复扣减联接 | `v4.6.2`/`v5.0` | 口径重叠导致虚低上界；同季并存时只取保守合并 `min(U_struct_direct, U_direct_hk)`。 |
| 14 | 裸词白名单（`"丰利"`/`"瑞利"`/`"汇金"`）或把 `北京诚旸投资` / `159915` / `560170` 混入主估算/`huijin_core` | `v4.0` | 误匹配商业银行理财、私募与非汇金核心标的，永久禁止。 |
| 15 | 覆写本地 `tests/fixtures/backtest_fixture.db`（`cce73c61...`）或把审查临时目录合入仓库 | `v5.0.0` | 外部包夹具与 Git HEAD 基准不一致（B10 明确拒绝）；审计临时产物不入主仓库。 |
| 16 | 未经前瞻盲测晋级门控提前启用 `rob`/`floorrob`/`V + D/V_i >= 15%`/`open60`/`open100y` 替代主判 | `v4.6.1+` | 违背 [docs/PROSPECTIVE_EVAL_PROTOCOL.md](PROSPECTIVE_EVAL_PROTOCOL.md) 预登记门控与四维隔离原则（降低提示频次不等于提升真实身份精确率）。 |

---

## 4. 外部免费数据源矩阵与运维要点（V5.0.0 现状）

| 数据项 | 主/备接口 | 实现模块 | 关键防护与故障排查 |
|---|---|---|---|
| **9 条基准指数（含 `000010`）** | 主：新浪纯 JSON (`CN_MarketData`)；备：锁保护 `ak.index_zh_daily_sina`；兜底：腾讯 `fqkline` | `src/fetchers/market.py` | 核验 `benchmark_daily.volume_unit == 'sina_shares'`；定制指数缺失时回退 ETF 自身复权 NAV，绝不跨指数借用。 |
| **31 只 ETF 日线与真实成交额** | 主：锁保护新浪 `klc_kl.js`（V8 解密，真实成交额 `amount_is_estimated=0`）；纯 HTTP 备：东财 `push2his`；零 V8 兜底：新浪 JSON → 腾讯 `fqkline`（标 `amount_is_estimated=1`） | `src/fetchers/market.py` + `_ak_runtime.py` | 便携版经 `--collect-all py_mini_racer` 打包并由 `--self-test` 冒烟；既有真实成交额不被瞬时估算覆写。 |
| **官方日频 NAV（`DWJZ/LJJZ/FHSP`）** | 主：东财 `pingzhongdata/{code}.js`；备：`f10/lsjz` | `src/fetchers/market.py` | 经 `patch_etf_daily_rows()` 仅更新 `close > 0` 交易行，杜绝周末/停牌幽灵行；标准化 `fhsp` 防跨源伪修订。 |
| **近 5~6 日 5m 尾盘量能** | 腾讯 `mkline?param=...,m5,,320` | `src/fetchers/market.py` | 严格门槛 `bars >= 47 && min_hhmm <= '0935' && max_hhmm >= '1455'`，防截断首日污染。 |
| **沪深官方日频份额 & 17 对照池 & 池外雷达** | 上交所 `ak.fund_etf_scale_sse`；深交所 `ak.fund_etf_hist_szse`（45天分片保留14天跨片）+ 日期校验兜底 `scale_szse` | `src/fetchers/shares.py` | 通常盘后 `19:30~21:00` 更新；单次复用全市场回包抽取 17 对照池与池外宽基雷达；缺数优先检查/升级 `akshare`。 |
| **双锚底牌（Top-10 + `cyrjg`）+ `JJGG` + `gmbd`** | 东财 `RPT_F10_FUND_HOLDERTOP10`（分页报错弃脏快照）、`cyrjg`、`JJGG`、`gmbd` | `src/fetchers/holdings_ann.py` | 4月/9月每 3 天追更，平时 7 天检查；2026 中报起取消实名前十表后已做制度兼容提示。 |
| **官方公告与主体事件** | 巨潮 `https://cninfo.com.cn`（`pageSize=50, 1..10` 分页去重）+ 证监会 `c100028` + 国新 + 诚通 + `config/policy_events_seed.yaml` | `src/fetchers/holdings_ann.py` | 先判减持/退出再判增持；结构化区分主体、资产范围（`A_BROAD/SOE_THEME/HK_THEME`）与执行阶段。 |
| **北向季度持仓（零 PDF）** | 港交所 `mutualmarket.aspx`（`t=sh`/`t=sz`）+ 上交所沪股通全分页（双源校验） | `src/fetchers/northbound.py` + `northbound_sync.py` | 纯 `requests + BeautifulSoup(html.parser)`；按 `_CONNECT_PUBLICATIONS` 第 5 个沪深股通交易日对齐；每年维护须复核港交所日历。 |
| **31 只 ETF 季报联接精确份额（离线按季）** | 证监会（CSRC）官方季报 PDF（`pdfplumber` + 守恒与占比双门禁） | `scripts/parse_quarterly_reports_pdf.py` | 不进入 `src/`；由 `maintenance.py` 在 Q2/Q3（及 4月/1月并入窗口）弹窗提醒运行。 |

---

## 5. GitHub 远端 vs 本地独占资产地图 & 2026-12-20 整理记录

### 5.1 云端 GitHub 与本地状态分界

- **GitHub 远端仓库**：`TRAAACER/ashare-national-team-radar`
  - 截至 `2026-12-21`，`origin/main` 与 Tag **`v5.0.1`** 已同步推送至 GitHub（触发 `.github/workflows/release.yml` 自动测试、构建并发布 Win64 便携版 Release），云端永久保留全部 **13 个历史 Tag**（`v3.1.0`..`v5.0.1`）及对应 GitHub Releases Win64 便携版 ZIP。
- **仅存于本机的 Git 忽略资产（换机迁移必带清单）**：
  - `data/gjdjk.db`（5 年生产主库、不可变台账与 `user_notes`）
  - `data/backups/gjdjk_pre_65row_backfill_20261220.db`（65 条回填前完整生产库备份）
  - `data/gjdjk_v311_backup.db`（`test_v4_spec_verification.py` `M0_v311` 核验依赖）
  - `data/backtest_5y.db`（只读 5 年离线回测库）
  - `data/v4_backtest_out/`（特别是 `eval_summary_5y.json`，为 pytest 硬依赖）
  - `data/desktop.lock`（1B 运行锁，勿手动删）、`data/gjdjk.ico`（桌面快捷方式图标）、`data/logs/app.log`
  - `.venv/`（可用 `pip install -r requirements-lock.txt` 重建）、`国家队动向监控.lnk`

### 5.2 Win11 换机迁移极简步骤

1. 先退出程序并停掉计划任务，完整拷贝整个项目目录（**特别确保带齐 `data/` 与其内 WAL 文件**）。
2. 新机安装 Python 3.12+，在根目录执行：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements-lock.txt
   .\.venv\Scripts\python.exe app.py --self-test
   ```
3. 注册定时巡检（注意：用户本机习惯为 **`23:00`**，脚本默认为 `22:30`）：
   ```powershell
   .\.venv\Scripts\python.exe app.py --enable-schedule --schedule-time 23:00
   ```
4. 双击 `启动国家队监控.vbs` 启动桌面看板。

### 5.3 2026-12-20 V5.0.0 大整理清理记录

在核验 GitHub 远端完整存有全部历史 Tag/Releases 并将所有 V5.0.0 审计与 65 条回填关键事实沉淀入 `AGENTS.md` 与本文档后，执行了以下经用户批准的工作区清理：
- **迁入保留**：`release_v5.0.0/backups/gjdjk_pre_65row_backfill_20261220.db` → `data/backups/gjdjk_pre_65row_backfill_20261220.db`。
- **完整保留**：`data/gjdjk.db`、`data/gjdjk_v311_backup.db`、`data/backtest_5y.db`、`data/v4_backtest_out/`、`data/desktop.lock`、`data/gjdjk.ico`、`data/logs/app.log`、`tests/fixtures/backtest_fixture.db`、`web/vendor/echarts.min.js`、`docs/{ALGORITHM_AUDIT_REPORT,UI_COPY_REVIEW_REPORT,GJDJK_v4.0_SPEC,PROSPECTIVE_EVAL_PROTOCOL,AGENT_MAINTENANCE_RUNBOOK}.md`、`scripts/{ablate_exclusionary_evidence,backfill_control_and_jjgg}.py`、`.venv/` 及全部运行脚本。
- **清理删除**：过期旧打包产物 `dist/` 与 `build/`（v3.1.0–v5.0.0 历史包均已在 GitHub Releases 或可由 `scripts/build_release.py` 重建）、已归档摘要的临时审计目录 `release_v5.0.0/`（并同步清理 `.gitignore` 对应条目）、6 个根目录历史送审压缩包 `*_for_review.zip`、根目录 `gjdjk_for_review.db`、未追踪旧文档 `GJDJK_算法完整规格与复核交付文档_v3.1.1.docx`、严重过期（停在 v4.4.0）的 `PROJECT_HANDOFF.md`、空/过期日志 `data/logs/{alert,stdio,window,crash}.log`、孤儿 `tests/fixtures/backtest_fixture.db-{shm,wal}`（主文件已为 `delete` 模式）及 `.pytest_cache/`。
