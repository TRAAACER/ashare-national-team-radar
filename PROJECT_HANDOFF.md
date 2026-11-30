# GJDJK（A股国家队宽基ETF动向监控）开发交接、架构规格与演进日志

> **本文档用途**：面向后续接手维护的开发者、AI Agent 或换机迁移时的本人。脱离历史对话上下文后，仅凭本文件与 [docs/GJDJK_v4.0_SPEC.md](docs/GJDJK_v4.0_SPEC.md) 即可完整理解本项目的设计红线、v4.1 双层量化引擎与方向判别机制、外部数据源特性、并发架构、5 年实证结果及日常运维方式。
>
> **最后更新**：2026-11-30（当前版本：**v4.4.0**，自动化回归测试 **93/93 通过**（含 `<2 MB` 冻结 CI 夹具零跳过实跑、12 项 v4.1.1 统一终判回归、8 项 v4.2/v4.3 波段回归与 10 项 v4.4.0 三速窗口回归），生产库实盘核验 **5 年 / 1,249 个已核实交易日** `2021-09-30 ~ 2026-11-27`，隔日直接反转 **0 次**，零动作季误报波段较 v4.3.0 腰斩 `22 → 11` 次，6 大外部固定历史事件 **6/6** 在 0~1 日内命中，5 年状态变更弹窗仅 **71 次**）

---

## 1. 产品定位与不可违背的设计红线

本项目是面向 A 股个人投资者的 **Win11 本地化「国家队（中央汇金、国新投资、中国诚通等）宽基 ETF 资金动向监控」桌面应用**，完全离线运行于本机，不依赖任何云服务器或外部数据库。

**后续任何开发或重构，必须严守以下 6 条用户明确确认的产品红线**：

1. **零后台常驻进程（0 MB 空闲内存）**
   - 不使用系统托盘驻留（已彻底移除 `pystray` / `APScheduler` 常驻方案）。
   - **定时巡检模式**（`pythonw.exe app.py --scheduled-check`）：由 Win11 原生任务计划程序（`GJDJK_DailyCheck`，免管理员权限）在每晚 **22:30** 交易所份额公布后唤醒执行，并开启 `StartWhenAvailable=True`（当晚关机错过时，下次开机自动补跑）；巡检完几秒即彻底退出，内存归零。
   - **看板浏览模式**（`pythonw.exe app.py`）：按需双击快捷方式打开独立浅色 `pywebview` 桌面窗口；点击右上角 `×` 关窗时优雅等待最多 `2.5s` 落盘后直接彻底退出（`os._exit(0)`）。
2. **大号、置顶、必须手动关闭的提醒卡片**
   - 仅当出现 **已核实（`VERIFIED`）的重大异动**、**新官宣公告** 或 **数据源故障预警（`HEALTH_ALERT`）** 时弹出 `600px` 宽的独立浅色高对比窗口（[src/alert_dialog.py](src/alert_dialog.py)），绝不自动消失，必须手动点击“我知道了”或“打开完整看板”。
   - **绝不对未核实的盘面猜想（`MARKET_PRELIM` / `SHARES_PARTIAL`）弹异动窗**。
3. **个人复盘批注与标签永久保留**
   - 用户的个人笔记与标签单独持久化于 `user_notes` 表，任何全量重算、数据库升级迁移或窗口日期裁剪均不得删除或覆盖（即便只填了标签、正文为空也必须完整保留）。
4. **单机回环实用主义，避免过度企业级防御**
   - FastAPI 严格绑定 `127.0.0.1` 仅本机使用，**不需要**引入登录 Token 或复杂鉴权中间件；但必须保留强类型 Pydantic 校验、Webhook URL 协议白名单（允许 `http://` 局域网与 `https://`）、前端 `escapeHtml()` 防 XSS 与 CSV 文本列防 Excel 公式注入。
5. **Windows 系统代理兼容性**
   - 本机可能存在拦截 `127.0.0.1` 或部分境内金融接口的系统代理，因此本地探活与外部抓取均通过 [src/fetchers/http_client.py](src/fetchers/http_client.py) 实现 `trust_env=False` 直连优先、失败再降级走系统代理。
6. **PowerShell 5.1 兼容注意**
   - 开发机默认 Shell 为 Windows PowerShell 5.1（不支持 `&&` 链式符，命令行多行脚本建议通过 `@' ... '@ | .\.venv\Scripts\python.exe -` 执行）。

---

## 2. 项目目录与核心模块全景

```text
d:\vibe coding\GJDJK\
├── app.py                        # 主入口：桌面窗口 / --scheduled-check / --sync-only / --server-only / --self-test
├── config/
│   ├── watchlist.yaml            # 31只宽基ETF（含 exact_index/issuer 与 12只 huijin_core）、17只精选对照池、8大宽基组、9条基准指数(含000010)、分级清洁白名单(A/B/B_CANDIDATE/C)
│   └── policy_events_seed.yaml   # 国家队官方主体历史事件可审计静态种子库（严格 PIT，仅已执行 ETF 事件短窗激活）
├── docs/
│   └── GJDJK_v4.0_SPEC.md        # GJDJK v4.0 底层锁定规格书（不可变历史契约，受自动化测试守卫）
├── data/                         # [Git忽略] 本地持久化目录
│   ├── gjdjk.db                  # SQLite WAL 生产主库（5年行情/真实成交额/NAV/份额/17对照池/日志/双锚底牌/库存/总申赎/辅助事件/公告/笔记/Outbox）
│   ├── gjdjk_v311_backup.db      # v3.1.1 升级前完整只读备份
│   ├── backtest_5y.db            # 独立 5 年离线回测验证库（含季报大额持有人辅表与 Phase 4 两融/期货离线消融表）
│   ├── gjdjk.ico                 # 自动生成的桌面图标
│   └── logs/                     # app.log / alert.log / stdio.log / crash.log
├── src/
│   ├── config.py                 # 路径常量、DEFAULT_SETTINGS（backfill_days=1250, scale_bs_pct=0.65）、发行人识别与 YAML 加载
│   ├── db.py                     # SQLite 数据访问层、幂等迁移、patch_etf_daily_rows、3张v4.1精简表、租约发布归属核验、Outbox、原子发布
│   ├── analyzer.py               # Layer 1 守恒库存核（V4_LOCKED_wcap、精确NAV拆合份、因果JJGG停牌校验、STRUCT_ONLY退出修复、9情景、t-1标尺、固定五灯）
│   ├── direction_engine.py       # Layer 2 独立方向与证据引擎（未截断 R_ff 对照残差、12核同步脉冲、5/20日持续性、E>=0.15散户否决阀、<5%三阶段新通道、五级证据徽章）
│   ├── sync_service.py           # 智能同步状态机（逐ETF持仓哈希重算、基准全败报错与北京时间陈旧检查、官方主体事件轮询、公告Outbox失败重试、标尺原子锁）
│   ├── server.py                 # FastAPI 本地接口（v4.1.0、三维仪表盘、历史 as_of 截断、双时钟与同季抵消率/联接季频持仓、标尺并发 409 Conflict、5年导出）
│   ├── notifier.py               # 5 通道通知分发（Win11大卡片、飞书、企微、Server酱/PushPlus、自定义Webhook）
│   ├── alert_dialog.py           # 独立进程大号置顶提醒卡片（展示估算中心与 9 情景敏感性区间、健康预警）
│   ├── autostart.py              # Win11 任务计划程序管理（GJDJK_DailyCheck，默认22:30 + StartWhenAvailable）
│   ├── window.py                 # Edge --app 降级窗口启动器
│   ├── icon_gen.py               # 本地矢量 ICO 图标生成
│   └── fetchers/
│       ├── http_client.py        # 代理感知容错 HTTP 客户端（直连优先 → 系统代理回退 + HTTP 429/503/514 退避）
│       ├── market.py             # 锁保护新浪 klc_kl.js 真实成交额主源 + 零V8降级 + pingzhongdata 官方NAV + lsjz 分页兜底 + 5年基准修复 + 5m 15:00 校验
│       ├── shares.py             # 上交所/深交所官方日频 ETF 份额 + 零额外请求 17 对照池抽取 + 池外宽基异动雷达旁路
│       └── holdings_ann.py       # Top-10（分页报错弃脏快照）+ cyrjg（reconciled_ok=-1 UNKNOWN）+ JJGG 精确披露日/停牌 + gmbd 总申赎 + 证监会/国新/诚通事件源与结构化分类
├── scripts/
│   ├── build_release.py          # Win64 PyInstaller --onedir 便携版打包（含 policy_events_seed.yaml、py_mini_racer 与 EXE --self-test 门控）
│   ├── backfill_control_and_jjgg.py # 17 只精选对照池、JJGG 精确披露日/停牌与 gmbd 总申赎回填工具
│   ├── parse_quarterly_reports_pdf.py # 离线/按需季报大额持有人与联接精确份额 PDF/文本解析器（强制守恒校验，严禁 2026+ 作汇金正触发）
│   ├── ablate_exclusionary_evidence.py # Phase 4 中金所期货基差 + 沪深两融 5 年离线消融研究脚本
│   ├── build_ci_fixture.py       # 构建 <2 MB 冻结真实数据 CI 夹具库脚本
│   ├── migrate_v4_5y.py          # 5 年生产库幂等迁移工具（100% 保护 user_notes）
│   ├── build_backtest_5y.py      # 独立 5 年离线回测库建库脚本
│   ├── eval_v4_5y.py             # 复用生产核的 5 年全切片（5 切片+无条件精确率+Layer 2 消融）验证脚本
│   └── eval_direction_accuracy.py # 2021Q1–2025Q4 季报实名归属链构建与 v4.0 vs v4.1.0 vs v4.1.1 端到端方向精确率对比脚本
├── web/
│   ├── index.html                # 单页浅色仪表盘（三维主卡、五级证据徽章、池外雷达卡、双时钟/抵消率/联接季频底牌、分页日志、b_s 标尺设置）
│   ├── app.js                    # 前端交互 v4.1（ECharts dataZoom、历史 as_of 视图、三维提示条、409 冲突提示与诚旸新标签）
│   ├── styles.css                # Win11 Fluent 浅色高对比样式（含证据徽章与吸顶滚动表格）
│   └── vendor/
│       └── echarts.min.js        # 本地离线 ECharts（1.03 MB，无外网 CDN 依赖）
├── tests/
│   ├── fixtures/
│   │   └── backtest_fixture.db   # 1.59 MB 冻结真实数据夹具库（CI 必跑零跳过）
│   ├── test_core.py              # 核心框架、P0/P1、健康监控与鸽笼移除回归测试
│   ├── test_v4_production.py     # v4 生产引擎、5年解截断、防幽灵行、PRELIM A_prev、断档与 API 集成测试
│   ├── test_v4_spec_verification.py # v4.0 底层规格契约与 5 年离线库实证检验测试
│   ├── test_phase1_to_4_upgrades.py # v4.1 阶段 1–4 全部核心改造、TOCTOU 409、PIT 隔离与解析回归测试
│   ├── test_v411_unified_decision.py # v4.1.1 统一终判契约、告警载荷、范围匹配、对照连续性与季报回退测试（T01–T12）
│   └── test_ci_frozen_fixture.py # 冻结真实夹具端到端重算、反例日与 API 强断言测试
├── .github/workflows/release.yml # GitHub Actions push/PR 锁定依赖自动测试 + Windows 打包发布流
├── 启动国家队监控.vbs             # 无黑框启动桌面窗口（调用 .venv\Scripts\pythonw.exe app.py）
├── 开启晚间自动巡检.bat           # 一键注册 Win11 每日 22:30 定时巡检任务
├── 关闭自动巡检.bat               # 一键卸载定时巡检任务
├── LICENSE                       # MIT 开源协议
├── requirements.txt              # Python 宽松依赖清单
├── requirements-lock.txt         # 经验证的锁定构建依赖清单（无 BOM）
├── README.md                     # 项目简介与快速使用说明
└── PROJECT_HANDOFF.md            # 本文档
```

---

## 3. 量化分析引擎 v4.0（`V4_LOCKED`）核心摘要

> 完整数学公式、参数推导与 5 年消融裁决见 [docs/GJDJK_v4.0_SPEC.md](docs/GJDJK_v4.0_SPEC.md)。

### 3.1 严格分层监控池与分级清洁白名单（`config/watchlist.yaml`）
- **31 只全宽基池 & 9 条基准指数**：覆盖 `HS300`、`SZ50`、`ZZ500`、`ZZ1000`、`A500`、`CYB`、`KC50`、`SOE` 8 大宽基方向；每只 ETF 显式标注 `exact_index`（`510180 -> 000010`、`560070 -> 932039`、`560170 -> 932038`，严禁跨指数借用对照），增配 `000010`（上证 180，`dashboard_visible: false`）专供 `510180` 精确因果位置与波动率计算。
- **静态 12 只中央汇金核心池（`huijin_core: true`）**：固定用于 `VERIFIED` 数据完备性硬门控与独立 `tail_badge` 12 核金额加权口径（`510300/510310/510330/159919`、`510050/510180`、`510500/512500`、`512100/159845/560010/159629`）。`159915` 与 `560170` 绝不混入 `huijin_core`。
- **动态高证据核心通道 $\mathcal{E}_t^{\text{hi}}$**：采用双阈值滞回缓冲（非核心 `>=0.45` 进入 / `<0.35` 退出；静态核心连续 5 日同时满足 `p_prev < 0.25` 且 PIT 锚点 `< 0.35` 才暂降、`>=0.35` 立即恢复；空集兜底回退静态 12 核）。
- **分级清洁实体白名单**：`A_HUIJIN`（狭义汇金）+ `B_POLICY`（国新/诚通金控/证金/外管局）计入主估算；`B_CANDIDATE`（`北京诚旸投资`）与 `C_LONGTERM`（社保/养老）仅独立展示归档，绝不计入主估算 `A+B`；彻底删除高误报裸词 `"丰利"`、`"瑞利"`、`"汇金"`。

### 3.2 精确 NAV 拆合份、严格 PIT 双锚点与 `V4_LOCKED` 守恒递推
1. **精确折算与断档隔离**：使用东财官方日频 `NAV` 与 `nav_pct_chg` 计算 $a_t = \frac{\text{NAV}_{t-1}(1+r_t^{\text{nav}})}{\text{NAV}_t}$，叠加份额同向跳变交叉确认，标记 `split_adjusted` 并精确对齐 $S_{t-1}^{\text{adj}} = a_t S_{t-1}$（5 年实证 15/15 全命中，>5% 现金分红与暴涨日 0 误报）；缺 `nav_pct_chg` 时回退启发式隔离（`split`，流量置 `NULL`）。若中间交易日有行情但缺失官方份额，次日严格标 `gap` 且流量置 `NULL`（严禁合并两天流量）。
2. **双锚点 PIT 与重放修订**：`published_at <= trade_date` 无 `break` 查询最新实名 Top-10（`etf_holdings_raw`）与后实名 `cyrjg` 持有人结构（`etf_holder_structure`）；新报告披露日沿历史日差重放校准并输出 `inventory_revision_yi`（绝不计入当日交易、绝不回写过去预测）。断锚冷启动（`d_start > max_named_rd`）采用拆合份不变的比例截顶初始化 `r_0 = min(r_named, (direct_inst_shares / 1e8) / total_shares_yi)` 并标 `cold_start_broken_anchor: true`。
3. **守恒库存内核与真实 9 情景**：彻底删除旧版单日「鸽笼强制卖出」与零匹配静态回退（未匹配统一 `w_zero = 0.005` + 弱通道 `2.5x` 赔率上限）。单步递推严格保证 $0 \le L_t \le H_t \le U_t \le S_t$，融合同精确指数对照残差（`use_ctl=True`）、对称真实申赎-成交效率 $E$（`amount_is_estimated=0` 启用）、相对流冲击强度与严格因果 `t-1` 双向逆周期位置；沿 $(m_{\text{buy}}, m_{\text{sell}}) \in \{0.5, 1.0, 2.0\}^2$ 跑 9 条完整守恒路径，未舍入先按路径求和再取 `[min, center, max]`，同时保留 `M4` 估算作诊断对照。

### 3.3 无内生性 `t-1` 双锚标尺、统一状态机与固定五维信号灯
- **双锚标尺**：分母严格取前日总规模 $A_{\text{prev}} = \sum S_{i,t-1} P_{i,t-1}$（即使在 `MARKET_PRELIM` / `SHARES_PARTIAL` 日亦准确保留），滚动 120 日 `VERIFIED` 序列稳健 `median + 2 * 1.4826 * MAD`，权重 `w_hist = clip((n - 20)/160, 0, 0.25)`；默认锁定 **`b_s = 0.65%`（`b_m = 0.26%`）**，硬下限 `T_m >= 12亿 / T_s >= max(30亿, 1.85*T_m)`，设置页支持 `0.60% / 0.65% / 0.70%` 切换。
- **统一状态机**：完全由 `V4_LOCKED` 估算中心 $\widehat{F}$ 与 9 情景包络 $[\widehat{F}_{\min}, \widehat{F}_{\max}]$ 驱动（`ROTATION` / `STRONG_BUY` / `STRONG_SELL` / `MODERATE_BUY` / `MODERATE_SELL` / `UNCERTAIN` / `QUIET`）；仅 `VERIFIED` 日且满足统一门控才触发弹窗/Webhook，绝不允许量能热度覆盖估算方向。
- **固定权重五维信号灯（永不重归一化）**：`国家队估算净买卖 (35%)`、`库存与实体证据纯度 (20%)`、`同指数对照残差 (15%)`、`真实申赎-成交效率 (15%)`、`逆周期位置与量能 (15%，彻底去自耦合)`；综合强度分 `nt_confidence` 为方向感知聚合（反向亮灯显式扣分，`na` 贡献 `0`，`UNCERTAIN` 硬封顶 `<= 49`）。原尾盘 30 分脉冲独立降级为仅按静态 12 核金额加权的 **0% 权重扩展角标（`tail_badge`）**。

---

## 4. 外部数据源矩阵与故障运维手册

| 数据项 | 主/备接口实现 | 对应文件 | 常见风险与防护方式 |
|---|---|---|---|
| **9 条基准指数日线（含 `000010`）** | 主：新浪纯 JSON (`CN_MarketData`, 支持 1350 日)<br>长周期备：锁保护 `ak.index_zh_daily_sina`<br>终极兜底：腾讯 `fqkline` | [src/fetchers/market.py](src/fetchers/market.py) | 窗口首日 `pct_chg=None` 由库内前收补算；定制指数 `932039`/`932038` 或 `000010` 缺失时回退 ETF 自身复权 NAV，绝不跨指数借用。 |
| **31 只 ETF 日线与真实成交额** | 主：模块级锁保护新浪 `klc_kl.js` / `ak.fund_etf_hist_sina`（真实成交额 `amount_is_estimated=0`）<br>可选纯 HTTP 备：东财 `push2his`（遇反爬自动跳过）<br>零 V8 无条件兜底：新浪纯 JSON → 腾讯 `fqkline`（显式标 `amount_is_estimated=1`） | [src/fetchers/market.py](src/fetchers/market.py) | 便携版经 `--collect-all py_mini_racer` 打包 V8 动态库并由 `--self-test` 冒烟验证；任何 V8 异常均静默降级不崩退；`db.upsert_etf_daily_rows` 保护既有真实成交额不被瞬时估算覆盖。 |
| **官方日频 NAV (`DWJZ/LJJZ/FHSP`)** | 主：东财 `pingzhongdata/{code}.js`（6 线程 31 只约 3 秒全历史）<br>备：`api.fund.eastmoney.com/f10/lsjz` | [src/fetchers/market.py](src/fetchers/market.py) | 统一经 `db.patch_etf_daily_rows()` 仅更新已存在 `close > 0` 交易行，杜绝周末/停牌日插入 `close=NULL` 幽灵行。 |
| **近 5~6 日 5 分钟 K 线** | 腾讯 `mkline?param=...,m5,,320` | [src/fetchers/market.py](src/fetchers/market.py) | v4.0 收紧门槛为 **`bars >= 47 && min_hhmm <= '0935' && max_hhmm >= '1455'`**，彻底剔除缺开盘截断首日与半日；经 `patch_etf_daily_rows` 写入。 |
| **上交所/深交所官方日频份额** | 上交所：`ak.fund_etf_scale_sse`<br>深交所：`ak.fund_etf_hist_szse`（45 天分片）+ 日期校验兜底 `ak.fund_etf_scale_szse` | [src/fetchers/shares.py](src/fetchers/shares.py) | 通常盘后 `19:30~21:00` 更新；无明确匹配日期列的快照硬拒绝；经 `patch_etf_daily_rows` 写入。若连续缺数优先升级 `akshare`。 |
| **双锚点底牌（Top-10 + `cyrjg`）** | 实名：`RPT_F10_FUND_HOLDERTOP10`（`max_periods=12`, `pageSize=100` 分页，保留 `holder_rank`）<br>结构：`FundArchivesDatas.aspx?type=cyrjg`（自动判联接口径并对齐最近交易日份额对账） | [src/fetchers/holdings_ann.py](src/fetchers/holdings_ann.py) | 4 月初/9 月初落后法定披露期时每 3 天自动追更，平时每 7 天例行检查；新报告期落地自动触发全量重算。 |
| **国家队官宣公告** | 巨潮资讯 `cninfo.com.cn/new/fulltextSearch/full` | [src/fetchers/holdings_ann.py](src/fetchers/holdings_ann.py) | 先判「减持/退出动态」再判增持/ETF/要约，彻底杜绝减持公告误标增持。 |

---

## 5. 数据库 Schema 与并发控制（`src/db.py`）

SQLite 开启 `WAL`、`foreign_keys=ON`、`busy_timeout=30000`：
- **核心业务表**：
  - `benchmark_daily`、`etf_daily`（原始行与派生列分离写入；`patch_etf_daily_rows` 仅更新 `close > 0` 交易行；保护真实成交额不被估算覆盖）；
  - `etf_holdings_raw`（主键 `(code, report_date, holder_rank)`，整份快照事务替换，完整保留同名持有人与 `entity_tier`）；
  - `etf_holder_structure`（`cyrjg` 官方第二锚点，含 `wide_inst_shares`、`direct_inst_shares`、`inst_includes_internal`、`reconciled_ok`）；
  - `etf_inventory_daily`（逐 ETF 逐日 `h_est_yi`、`[h_low_yi, h_high_yi]`、`inventory_revision_yi`、9 情景上下界、`m4_dF_yi`、`ctl_residual_pct`）；
  - `daily_logs`（含 `scale_json`、`meta_json`：`estimator_version="v4.0"`、`tail_badge`、`inventory_revision_total_yi`、`m4_total_yi`、`direct_inst_cap_active`、`cold_start_broken_anchor`、`aum_prev_yi`）；
  - `etf_gross_flows`（v4.1 新增：东财 `gmbd` 季频总申购/总赎回与抵消率 `K/C`，过滤非季末 `NULL` 并兼容发起式份额差）；
  - `control_etf_daily`（v4.1 新增：17 只精选核实同精确指数对照 ETF 日频份额与官方 NAV，零额外交易所份额调用）；
  - `etf_aux_events`（v4.1 新增：JJGG 精确报告披露日 `REPORT_PUB`、因果官方停牌/折算 `HALT_SPLIT`、零成本池外宽基异动 `OUT_OF_POOL_RADAR` 与联接季频持仓 `FEEDER_QUARTERLY`）；
  - `etf_holdings`（只读兼容旧表）、`announcements`（扩展主体/资产范围/动作/阶段与 `is_executed_etf` 结构化字段）。
- **高可靠运维表**：`user_notes`（永久独立保留）、`notification_outbox`（`BEGIN IMMEDIATE` 原子认领与近 14 日失败通道自动重试）、`sync_leases`（Windows `OpenProcess` PID 存活检测 + 发布事务归属核验）、`sync_runs`、`app_settings`（清理失效死配置 `alert_score_min`/`alert_active_lamps_min`）。

---

## 6. 五年实证与生产库核验成绩单（`2021-09-30 ~ 2026-11-27`）

在 `V4_LOCKED`（`b_s = 0.65%`）下，独立 5 年离线回测库与升级后的正式生产库 `data/gjdjk.db`（`1,249 / 1,249 VERIFIED`，`0` 幽灵行，`0` 守恒违约）全部关键指标精准对齐：

1. **5 年跨周期精度与 2026H1 机构双上界**：
   - 8 期双边实名已持仓 MAE 降至 **`65.86亿`**（较 v3.1.1 降 `-9.5%`，较 M4 降 `-18.5%`，较单边 `M5_gpt` 降 `-24.2%`），2022–2024 样本内与 2025 样本外双优；
   - `2026H1` 总估算 **`-13,914.7亿`**，12 核宽/剔联接违约由 M4 的 `67.22 / 160.41亿份` 暴降至 **`13.27亿份 (2只) / 19.24亿份 (3只)`**（直持违约下降 **`-88.0%`**）；
   - 零匹配噪音治理：`2025-11~12` A500 归因压降至 **`+15.97亿`**（降 `-92.3%`），`588000` `2026-11-27` 降至 **`-0.20亿`**。
2. **关键历史节点全命中（`b_s = 0.65%`）**：
   - `2024-01-16`：`STRONG_BUY +37.7亿 [+21.1 ~ +67.9]`
   - `2025-04-07 / 04-08`：`STRONG_BUY +470.4亿` / `STRONG_BUY +986.3亿`（2025 全年仅 4 强买 / 0 强卖 / 36 温和日）
   - `2026-04-20`：`STRONG_SELL -74.4亿 [-79.5 ~ -68.9]`
   - `2026-07-31`：`ROTATION -14.0亿 [-21.2 ~ -8.8]`（彻底消灭原版方向矛盾）
   - `2026-11-26`：`STRONG_BUY +99.7亿`，12 核 `tail_badge` 精准命中 **`31.1%`**（且已清除 `2026-11-18` 截断首日脏尾盘）
   - `2026-11-27`：`STRONG_BUY +372.4亿 [+325.1 ~ +400.4]`（249 日窗口共 108 强日：45 买 / 63 卖，9 日调仓）

---

## 7. 版本演进简要日志

- **v1.0**：初版基础框架（FastAPI + SQLite + 沪深份额抓取 + 托盘常驻）。
- **v2.0**：重构为 Win11 零后台架构；新增 `600px` 手动关闭置顶大卡片；升级至 31 只宽基 ETF 与 8 大宽基曲线自由切换。
- **v3.0**：吸收首轮全面审阅修复 `P0-1 ~ P2-5`（严格 `VERIFIED` 门控、12 只 `huijin_core`、PIT 底牌、原子发布、跨进程租约、Outbox 分通道重试、独立 `user_notes`、CSV 公式中和等）。
- **v3.1 / v3.1.1**：低位暴涨初判保护、单边大卖鸽笼底线、Win11 原生 `GJDJK_DailyCheck` 每晚 `22:30` 定时任务、4月/9月定期报告追更与数据源异常预警、便携版 EXE 打包。
- **v4.0.0**：
  - 全面落地 [docs/GJDJK_v4.0_SPEC.md](docs/GJDJK_v4.0_SPEC.md) 锁定规格：`V4_LOCKED` 守恒库存递推引擎（彻底移除旧版鸽笼与零匹配回退）、真实 9 情景联合路径、官方日频 `NAV` 精确拆合份、同精确指数对照残差（含 `000010` 上证 180）、分级清洁白名单与东财 `cyrjg` 官方第二锚点、无内生性 `t-1` `A_prev` 双锚标尺（默认 `b_s = 0.65%`）、固定权重方向感知五维信号灯与 12 核 `tail_badge`；全链路 5 年解截断。
- **v4.1.0**：
  - **双层方向架构与三维呈现**：保留 `V4_LOCKED_wcap` 守恒核作为 Layer 1 基准，新增独立 [src/direction_engine.py](src/direction_engine.py)（Layer 2）融合 **17 只精选对照池的未截断自由流通残差 `R_ff`**（多对照覆盖率 `20.2% → 84.4%`）、**12 核跨标的同步脉冲**、**5/20 日多尺度持续性**、**`E >= 0.15` 散户否决阀** 与 **官方已执行 ETF 事件短窗**，前端三维展示观测净申赎 / 证据徽章与方向 / 条件估算与 9 情景敏感性区间；
  - **核心准确性与反例突破**：上线覆盖全部 `w_prior < 5%` 的三阶段 `NEW_CHANNEL_CANDIDATE` 旁路，将 `2024-09-30 / 10-08` 924 狂热日标为 `CONFLICT`；修复 `STRUCT_ONLY` 通道退出锁死与 `w_prior` 截顶，拆出实名/结构双时钟；完成中金所期货与沪深两融 251 日离线消融并证实不盲目入生产；
  - **数据增强与工程收口**：接入证监会首页 + 国新 + 诚通官方事件源及 `config/policy_events_seed.yaml`、东财 `gmbd` 同季抵消率 `K/C`、91 条联接季频持仓、零成本池外宽基异动雷达与 JJGG 精确披露日/因果停牌校验；构建 `<2 MB` 冻结 CI 夹具与 `requirements-lock.txt`（63/63 全绿）。
- **v4.1.1**：
  - **统一终判决策契约（单一真源）**：[src/direction_engine.py](src/direction_engine.py) 输出唯一 `decision`（`final_direction` / `evidence_tier` / `alert_kind` / `official_scope_status`）统一治理 `daily_logs.verdict_code`、桌面/Webhook 告警、看板 Hero 主胶囊、窗口统计与日志导出；`CONFLICT` 严格优先且绝不被官宣短窗覆盖，补齐七态证据等级（新增 `INSUFFICIENT_EVIDENCE` / `NO_SIGNAL`，消除 543 个平静日误标 `HIGH_EVIDENCE_CORE`）；`ANOMALY_NEW_CHANNEL` 支持独立候选告警与去重（且不覆盖真救市 `MODERATE_BUY` 主结论）；
  - **官方事件范围与方向校验 + 种子纠偏**：拆分纠偏 2025-04-07 国新已执行公告与 2025-04-08 800 亿再贷款计划公告，新增 `A_BROAD / SOE_THEME / HK_THEME` 范围与方向对齐校验（`2024-06-19` 港股主题不再误标 `OFFICIAL_CONFIRMED`），修复 `"将以"/"答记者问"` 解析与静态种子 DB 原位迁移；
  - **对照池严格连续性、升级迁移与脚本加固**：`control_etf_daily` 强制相邻交易日连续性且移除 `p_nav=1.0` 兜底，消除主池对照当日正流入选择偏差，12 核同步新增跨宽基组去重，新通道无真实成交额禁止绕过 `E>=0.20`；补齐 v4.0→v4.1 升级自动对照池回补门控、历史公告 `until_date` 零前视截断、季频日内真实抵消率 `K_c/C = (C - Σmax(D_t,0))/C`、0~3 交易日窄窗停牌豁免、季报 PDF 失败回退通道 2 与分片原子写入。
- **v4.2.0**：
  - **严格因果多日波段状态机与防隔日翻脸（[src/direction_engine.py](src/direction_engine.py) `WaveRegimeTracker`）**：解决国家队模型隔日买/卖翻脸痛点；5 年 1,249 个核实日隔日反转 `42 → 0` 次，审计季频买盘精确率 `49.18% → 56.16%`，2026-11-24 转为 `WAVE_PULLBACK`。
- **v4.3.0**：
  - **双速架构（滚动 5 日周度波段主判断 + 单日极端突击/官宣急报）**：把「观测窗口长度（5 日周度）」与「刷新频率（每日盘后滚动）」解耦；[src/autostart.py](src/autostart.py) 升级为周一至周五 22:30 静默巡检。
- **v4.4.0（当前版）**：
  - **三速架构（1日独立急报 + 5日独立主判断 `2.5×T_s` + 10日中期趋势确认 `3.5×T_s`）与统一窗口内核（[src/direction_engine.py](src/direction_engine.py) `evaluate_window_slots` + 固定日历槽位 `WaveRegimeTracker`）**：
    - 彻底修复 4 类窗口/证据语义缺陷：① 固定交易日历槽位（缺数记 `verified=False` 占位绝不向前借老日，`>25` 天长断档同步清空 `slot_history`）；② 窗口缓存保留历史 `CONFLICT` 标记并剔除冲突日复核（杜绝 924 狂热日残余金额污染后续 5/10 日窗口）；③ 5 日主判断真正与当日 `T_m` 门控解耦，并加入「新波段进入须当日同向」防左端滑出假触发守卫与 2 日降温滞回退出；④ 9 情景先沿同一 `(m_buy, m_sell)` 路径累加再取 `[min, max]` 包络，同步配对校验 `R_ff` 80% 覆盖率（不足 `4/5` 或 `8/10` 降级不授高证据）；
    - 独立 10 日窗口共享同一内核并对比前后不重叠 5 日输出四态趋势（启动 / 中期持续 / 放缓降温 / 转向观察），绝不覆盖 5 日转弱/转向；独立 1 日 `daily_event` 通道在波段内遇反向极端大单时不翻 5 日波段亦不静默吞没；收敛过度确定性措辞（去除“做市商库存回吐/套利回补”）；
    - 通知默认按波段状态变更去重（`ep:{episode_id}:{transition}` / `{d}:FLASH`，5 年总弹窗从 `243 → 71` 次，月均约 1.1 次），设置页新增 `notify_wave_daily_repeat` 开关；`sync_service.py` 升级为同时检查近 10 日实时对照覆盖；看板 Hero 卡新增「5日主判断 / 10日中期趋势 / 1日独立急报」三速状态条，CSV/Markdown 导出补齐三速字段；
  - **5 年全量端到端实证（[scripts/eval_direction_accuracy.py](scripts/eval_direction_accuracy.py)，1,249 个核实日）**：更正季频指标口径为「季频方向一致代理率」并新增非重叠波段评估、零动作季误报波段数与 6 大外部固定历史事件首检延迟——隔日反转 **`0`** 次、5 日内反转 `91 → 7 → 5` 次、零动作季误报波段 `85(v4.1.1) → 22(v4.3.0) → 11(v4.4.0)`（腰斩）、非重叠波段总数 `178 → 52 → 32`、6 大外部历史拐点 **`6/6`** 全部 0~1 日内命中、924 狂热日 `100%` 拦截、2026H1 纯 5 日误买波段 `0` 次；全量回归 **93/93 全绿**。

---

## 8. 换电脑迁移 & 开发测试常用命令

### 8.1 换机无缝迁移步骤（Windows 11）
1. 拷贝整个项目目录（**特别记得带上 `data/gjdjk.db`**，里面存着全部 5 年历史数据与你的个人复盘批注）。
2. 在新电脑安装 Python 3.12+，于项目根目录执行（PowerShell）：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip.exe install -r requirements.txt
   ```
3. 注册每日 22:30 定时巡检任务（或在打开软件后的「提醒与设置」页点击保存）：
   ```powershell
   .\.venv\Scripts\python.exe -c "from src.autostart import set_autostart; print(set_autostart(True, '22:30'))"
   ```
4. 双击 `启动国家队监控.vbs` 启动看板（或使用免安装便携版 `GJDJK.exe`）。

### 8.2 开发、迁移与验收命令速查
```powershell
# 1. 运行全部 83 项自动化回归、冻结夹具与规格检验测试
.\.venv\Scripts\python.exe -m pytest -v

# 2. 检查前端 JS 语法
node --check web/app.js

# 3. 冒烟自检（含 py_mini_racer 解密、17 对照池与政策事件种子校验）
.\.venv\Scripts\python.exe app.py --self-test

# 4. 命令行手动执行一次完整智能同步（或加 --force 强制重刷）
.\.venv\Scripts\python.exe app.py --sync-only

# 5. 模拟每晚 22:30 定时巡检（跑完即退出，0 MB 驻留）
.\.venv\Scripts\python.exe app.py --scheduled-check --delay 0

# 6. 独立季频实名链与 v4.0 vs v4.1.0 vs v4.1.1 vs v4.3.0 方向精确率对比回测
.\.venv\Scripts\python.exe scripts/eval_direction_accuracy.py

# 7. 构建并自检 Win64 免安装便携版 ZIP
.\.venv\Scripts\python.exe scripts/build_release.py --version v4.3.0

# 8. 查看当前 Win11 计划任务状态
Get-ScheduledTask -TaskName "GJDJK_DailyCheck" | Format-List TaskName, State, Actions, Triggers
```
