# AGENTS.md — GJDJK（A股国家队宽基 ETF 动向监控）AI 接手与开发手册

> **当前版本**：应用/发布 **`v5.0.1`** · 冻结量化引擎与前瞻台账口径 **`v4.6.1`**（见第 2 节双轨版本规则）  
> **定位**：面向 A 股个人投资者的 Win11 本地化、零后台常驻（0 MB 空闲内存）国家队宽基 ETF 资金流监测桌面应用。  
> **首次接手必读顺序**：本文件（操作红线与架构速查）→ [docs/PROJECT_HISTORY.md](docs/PROJECT_HISTORY.md)（v1.0–v5.0.1 完整演进、V5.0.0/V5.0.1 审查与 65 条回填记录、已证伪方案台账）→ [docs/AGENT_MAINTENANCE_RUNBOOK.md](docs/AGENT_MAINTENANCE_RUNBOOK.md)（定期维护 SOP）→ [docs/PROSPECTIVE_EVAL_PROTOCOL.md](docs/PROSPECTIVE_EVAL_PROTOCOL.md)（前瞻盲测与升级晋级门控）。

---

## 1. 不可违背的 6 条产品与工程红线（NEVER VIOLATE）

1. **零后台常驻进程（0 MB 空闲内存）**
   - 严禁重新引入系统托盘（`pystray`）或后台常驻调度（`APScheduler`）。
   - 定时巡检由 Win11 原生任务计划程序（`GJDJK_DailyCheck`）唤醒 `pythonw.exe app.py --scheduled-check`，跑完数秒即彻底退出；桌面窗口点右上角 `×` 优雅排空（`drain_service`）后退出。
2. **大号置顶手动关闭卡片（仅 `VERIFIED` / 官宣 / 故障 / 维护弹窗）**
   - [src/alert_dialog.py](src/alert_dialog.py) 弹出 `600px` 浅色高对比独立窗口，绝不自动消失，必须手动关闭。
   - **严禁对未核实的盘面猜想（`MARKET_PRELIM` / `SHARES_PARTIAL`）弹异动窗**。
3. **个人复盘批注永久保留**
   - `user_notes` 表独立持久化；任何重算、数据库迁移或窗口日期裁剪均不得删除或覆盖（仅填标签、正文为空也必须保留）。
4. **单机回环实用主义 + 基础安全底线**
   - FastAPI 严格绑定 `127.0.0.1`，不加冗余登录鉴权；但必须保留强类型 Pydantic 校验、CSP `script-src 'self'`、`Origin`/`Sec-Fetch-Site` 检查、1 MiB 流式请求体限制、Webhook URL 协议校验与 64 KiB 响应限流脱敏、前端 `escapeHtml()` 与 CSV 防公式注入。
5. **Windows 系统代理感知**
   - 所有外部 HTTP 与回环探活走 [src/fetchers/http_client.py](src/fetchers/http_client.py)（`trust_env=False` 直连优先，失败再回退系统代理），避免本机代理劫持 `127.0.0.1` 或境内接口。
6. **生产主链路严格零 PDF / 零 `lxml`**
   - `src/` 全目录禁止导入 `pdfplumber`、`fitz`、`pypdf`、`PyPDF2`、`pdfminer`、`lxml`（受 AST 回归测试强守卫）。
   - 离线季报 PDF 解析仅限 `scripts/parse_quarterly_reports_pdf.py`（依赖 `.venv` 的 `pdfplumber`）；运行时北向季度持仓采集走纯 `requests + BeautifulSoup(html.parser)`（[src/fetchers/northbound.py](src/fetchers/northbound.py)）。

---

## 2. 双轨版本号规则（App `5.0.0` vs 冻结引擎 `v4.6.1`）

**绝对不要全局搜索替换把 `v4.6.1` 改成 `v5.0.0`！** 两套版本号有严格的职责边界：

| 轨道 | 当前值 | 受控位置 | 修改前提 |
|---|---|---|---|
| **应用 / 发布版本** | `5.0.1` / `v5.0.1` | `src/__init__.py` (`__version__`)、`src/server.py` (`FastAPI(version="5.0.1")`)、`web/index.html`、`web/app.js`、`scripts/build_release.py`、`.github/workflows/release.yml`、`README.md` | 随应用打包/工程迭代升级 |
| **冻结引擎 / 前瞻台账口径** | `v4.6.1` | `src/analysis_reporting.py` (`estimator_version` / `engine_revision`)、`src/server.py` (`st["engine_revision"]`)、`src/sidecar_evidence.py` (`SIDECAR_VERSION`)、`src/sync_service.py` (`latest_rev != "v4.6.1"` 自动重算判据)、`src/api_export.py` (Markdown 标题 `(v4.6.1)`) | **未通过 [docs/PROSPECTIVE_EVAL_PROTOCOL.md](docs/PROSPECTIVE_EVAL_PROTOCOL.md) 全部晋级门控前严禁更改** |

> **关键耦合陷阱**：
> 1. `SIDECAR_VERSION = "v4.6.1"` 直接参与 `get_sidecar_code_manifest()` 与 `get_sidecar_param_hash()` 哈希计算，改动会导致全部 5 个冻结模块 `param_hash` 漂移。
> 2. `tests/test_v4_spec_verification.py:428-430` 硬编码校验 `estimator_version` 前缀属于 `("v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6")`。
> 3. `src/sync_service.py:751` 在 `latest_rev != "v4.6.1"` 时会触发生产库全量重算。

---

## 3. 冻结算法不变式、指纹与核心红线

### 3.1 冻结模块与基准指纹（V5.0.0 定稿基线）

- **前瞻分界日（`PROVENANCE_CUTOVER_DATE`）**：`2026-12-15`（北京时间）。严禁给 `< 2026-12-15` 的存量记录补填当前时间戳，必须保持 `first_seen_at IS NULL, last_revised_at IS NULL`。
- **前瞻基线快照摘要（`pre_cutover_baseline`）**：`67511d66303a34b79d3c15072c57141d74a687184c748dd3c993523bd2ab6ab6`（受 `tests/test_v461_pseudo_revision_fixes.py:37` 守卫）。
- **当前多文件代码清单指纹（`code_hash`）**：**`3e8894eda2bac6ea`**（已通过 `.gitattributes` 统一全仓源码/配置为 LF，覆盖 `src/` 下全部 44 个 `.py` + `config/{watchlist,a_share_holidays,policy_events_seed}.yaml` 原始字节 + `SIDECAR_VERSION="v4.6.1"`，本机源码、GitHub 源码与 CI 便携包三端完全一致；历史 `v5.0.0` 对应指纹为本机混合 `fc5fb944cce90bc7` / GitHub LF `b91ec9cb4734e8ee` / ZIP CRLF `e164038331f9ec2a`）。
- **5 个冻结前瞻模块 `param_hash`（严禁漂移）**：
  - `main_verdict`: `fcd1fa0b43ec4e7e`
  - `hs300_corroboration`（主副核 `V`, `B=0.04805960187702434, M=0.43287107501885630`）: `9875b9e9db958e59`
  - `hs300_corroboration_rob`（月度稳健对照 `B=0.04406237000205922, M=0.46623420269020877`）: `66424bc30ad8d7ca`
  - `hs300_corroboration_floorrob`（60日量地板+稳健 `B=0.046507528749619616, M=0.42514128817608554`）: `fc7b469e113a5a43`
  - `reduction_lower_bound`（10% 主规格 / 20% 压力档）: `dc5b39bfd391b6ee`
- **冻结核心源码边界**：`src/analyzer.py`、`src/analysis_primitives.py`、`src/analysis_inputs.py`、`src/direction_engine.py`、`src/trading_calendar.py`，以及 `src/sidecar_evidence.py`（除披露后只读展示函数 `compute_reduction_bound_post_review` 外）均属算法冻结区；严禁未经预登记门控调整任何权重、阈值或公式。

### 3.2 物理与审计硬不变式

- **守恒不变式**：全 5 年逐 ETF 逐日满足 $0 \le L_t \le H_t \le U_t \le S_t$（`0` 违约）。
- **只读副核零回灌**：`src/sidecar_evidence.py` 与 `src/disclosure_checks.py` 绝不改动 Layer 1/2 主判与主告警。
- **4 个 SQLite 不可变触发器**：`shadow_evidence_ledger` 与 `input_revision_log` 的 `BEFORE UPDATE` / `BEFORE DELETE` 触发器严禁删除或绕过。
- **披露后收紧 Fail-Closed 规则**：
  - `direct_shares()` 严格要求精确整数 `closing_shares`、`conservation_ok is True`、`ratio_check_ok is True` 及 `report_end_shares` 占比校验（`|100*closing/S - ratio| <= 0.01`），严禁从 4 位小数 `*_shares_yi` 倒推估算；
  - 物理矛盾 `F_direct + HK > S_report + 0.01` 时必须 fail-closed 回退并标异常；
  - 同季存在 `cyrjg` 时取保守合并上界 `min(U_struct_direct, U_direct_hk)`，严禁重复扣减联接或在 `U_struct_direct` 上叠加扣减 HK；
  - 缺失与冲突均不等于零持有；沪市 SSE/HKEX 双源冲突置无效，仅双源重新一致才可解除；
  - C1 匿名险资排除法（如 `159629`）仅作人工参考，绝不写入生产上界或实名锚。
- **白名单与核心池隔离**：`A_HUIJIN` + `B_POLICY` 计入主估算；`B_CANDIDATE`（北京诚旸投资）与 `C_LONGTERM`（社保/养老）绝不入主估算；静态 12 核 `huijin_core` 锁定为 `510300/510310/510330/159919`、`510050/510180`、`510500/512500`、`512100/159845/560010/159629`（`159915` 与 `560170` 绝不入 `huijin_core`）；永不恢复裸词 `"丰利"` / `"瑞利"` / `"汇金"`。

---

## 4. V5.0.0 架构与模块全景

```text
app.py                          # 主入口：桌面窗口 / --scheduled-check / --sync-only / --server-only / --self-test / --enable-schedule
config/
  watchlist.yaml                # 31 只主池 ETF（12 只 huijin_core + exact_index + feeder_mode）、17 只精选对照池、8 宽基组、9 基准指数(含000010)、官方拆合份表
  a_share_holidays.yaml         # 离线确定性 A 股休市日历（verified_years 含 2027，provisional_years 含 2028）
  policy_events_seed.yaml       # 官方主体历史事件 PIT 种子库（含 2025-04-08 诚通 ETF 增持独立种子）
src/
  __init__.py                   # 应用版本号 __version__ = "5.0.0"
  config.py                     # 路径常量（冻结版 WEB_DIR=BUNDLE_DIR/"web"）、默认设置、字节缓存 YAML 加载
  # --- 核心量化引擎（冻结 v4.6.1 口径）---
  analyzer.py                   # Layer 1 守恒库存核（V45_PROD_SPEC + V4_LOCKED 兼容、因果 r_hot 狂热缓冲、精确 NAV 拆合份、t-1 双锚标尺）
  analysis_inputs.py            # 分析输入装载、17 对照池因果僵尸降权（w_zz=0.35）与 PIT 锚点解析
  analysis_primitives.py        # 实体清洁分类、折算检测、单步守恒递推、五灯与方向感知综合分
  analysis_reporting.py         # 日频/区间汇报组装、自然化中文摘要、estimator_version="v4.6.1"
  direction_engine.py           # Layer 2 三速窗口核（1d急报 / 5d主判断 2.5×T_s / 10d确认 3.5×T_s、固定槽位、CONFLICT记忆、防抖、<5%新通道）
  trading_calendar.py           # 离线确定性 A 股交易日历与 next_trading_day(T)
  # --- 只读副核、披露后核算与前瞻台账 ---
  sidecar_evidence.py           # 只读副核（B1 V/rob/floorrob、B2 减持下界、四态定格、多文件 code_hash、param_hash、影子台账生成）
  disclosure_checks.py          # [V5.0.0] 纯数值披露后守恒/占比/北向归属/就绪校验（零网络、零存储、零 PDF）
  revision_evidence.py          # 输入字段修订对比与防时间旅行判定
  # --- 存储与事务运行时 ---
  db_schema.py                  # 完整表结构、幂等迁移、3 个安全索引与 4 个只追加不可变触发器
  db_runtime.py                 # [V5.0.0] DatabaseRuntime、read_snapshot()(?mode=ro+query_only)、延迟 WAL 协商、双检租约、原子发布
  db_inputs.py                  # 行情/份额/NAV/公告写入与字段级首见/防伪修订逻辑
  db.py                         # SQLite 数据访问主门面（业务查询、原子发布、Outbox、user_notes）
  # --- 同步调度、健康快照与采集器 ---
  sync_service.py               # 智能同步主状态机、基准/份额/双锚/事件/北向调度、重算与台账入账
  sync_runtime.py               # 单次取消 _job_cancel vs 永久 _stop_requested 隔离
  sync_jobs.py                  # [V5.0.0] 原子作业槽位与租约预留
  sync_health.py                # [V5.0.0] 轻量日期聚合 HealthSnapshot（/api/status?brief=true 仅 ~7ms）
  northbound_sync.py            # [V5.0.0] 北向季度补采冷却、退避与入库编排
  maintenance.py                # 年度休市日历、半年度体检、非整数拆合份与 Q2/Q3 季报联接自动提醒
  fetchers/
    http_client.py              # 代理感知容错 HTTP（trust_env=False 直连优先 + 429/503/514 退避）
    _ak_runtime.py              # [V5.0.0] AKShare 串行化超时与取消守护
    _validation.py              # 采集器通用数值/日期校验
    market.py                   # 新浪 klc_kl.js(V8 真实成交额) + 零V8兜底 + pingzhongdata/lsjz NAV + 5m 尾盘 + 9 基准指数
    shares.py                   # 上交所/深交所官方份额 + 零额外请求 17 对照池 + 池外宽基雷达
    holdings_ann.py             # Top-10 + cyrjg + JJGG + gmbd + 巨潮 HTTPS 分页/证监会/国新/诚通事件
    northbound.py               # [V5.0.0] 零 PDF HKEX mutualmarket + SSE 沪深股通季度持仓双源校验（_CONNECT_PUBLICATIONS）
  # --- 本地 HTTP API 与桌面端运行时 ---
  server.py                     # FastAPI 应用装配、版本与中间件
  api_http.py                   # PUBLIC_FIELDS 白名单脱敏、CSP、Origin/Sec-Fetch-Site、1 MiB 流式限流、415/503
  api_queries.py                # [V5.0.0] read_snapshot() 统一只读视图查询辅助
  api_{dashboard,holdings,freeze,export}.py # 仪表盘、底牌/披露后核算、前瞻台账四态视图、无截断 CSV/MD 导出
  desktop_runtime.py            # [V5.0.0] OS 文件锁 desktop.lock、预绑定端口(SO_EXCLUSIVEADDRUSE)、排空、64位 HWND 唤起
  window.py / alert_dialog.py / notifier.py / autostart.py / icon_gen.py
  # --- 发布完整性与离线自检 ---
  release_check.py              # --self-test 静态资源(HTMLParser)、V8 冒烟、临时库 API 与源码摘要核验
  release_integrity.py          # [V5.0.0] release_manifest.json 封存、verify_installed() 反向扫盘/_PRIVATE/链接拦截、ZIP 二次校验
web/                            # 离线前端：index.html, styles.css, ui.js[V5.0.0], app.js, client.js, holdings.js, journal.js, settings.js, sidecar.js, vendor/echarts.min.js
scripts/                        # 离线工具(13)：build_release.py, verify_frozen_replay.py[V5.0.0], parse_quarterly_reports_pdf.py, eval_v45_is_oos.py, eval_direction_accuracy.py, eval_v4_5y.py, build_backtest_5y.py, build_ci_fixture.py, migrate_v4_5y.py, ablate_exclusionary_evidence.py, backfill_control_and_jjgg.py, verify_refactor.py, offline_paths.py
```

**SQLite 核心表速查（`data/gjdjk.db` 共 20 张表、4 个不可变触发器、WAL 模式）**：
- **行情与底牌/事件**：`benchmark_daily`、`etf_daily`、`control_etf_daily`、`etf_holdings_raw`、`etf_holder_structure`、`etf_gross_flows`、`etf_aux_events`（`REPORT_PUB`/`HALT_SPLIT`/`OUT_OF_POOL_RADAR`/`FEEDER_QUARTERLY`/`NORTHBOUND_QUARTERLY`）、`announcements`、`etf_holdings`（只读兼容旧表）。
- **分析与审计台账**：`etf_inventory_daily`、`daily_logs`、`shadow_evidence_ledger`（只追加，2 触发器）、`input_revision_log`（只追加，2 触发器）。
- **运维与个人数据**：`user_notes`（永久保留）、`notification_outbox`、`notifications_sent`、`sync_leases`、`sync_runs`、`app_settings`（另含 SQLite 内置 `sqlite_sequence`）。

---

## 5. 受保护本地资产与隐藏测试依赖（动前必看）

以下文件/目录存在**直接代码或 pytest 硬依赖**，严禁误删、误改或被测试直接锁库：

| 路径 | 追踪状态 | 关键作用与隐藏依赖 |
|---|---|---|
| `data/gjdjk.db` | 本地忽略 | 正式生产库（5 年历史 + 不可变台账 + `user_notes`）。**测试严禁直接 `Database(DB_PATH)`**，必须先以 `file:...?mode=ro` + `sqlite3.Connection.backup()` 拷贝到 `tmp_path`。 |
| `data/backups/gjdjk_pre_65row_backfill_20261220.db` | 本地忽略 | 2026-12-20 65 条 `FEEDER_QUARTERLY` 精确回填前的完整生产库备份（试用期保留，勿删）。 |
| `data/gjdjk_v311_backup.db`（及 `-shm`/`-wal`） | 本地忽略 | **隐藏测试依赖**：`tests/test_v4_spec_verification.py:434` 读取它验证 `M0_v311` 对原 v3.1.1 249 日实盘的精确复现。 |
| `data/backtest_5y.db`（及 `-shm`/`-wal`） | 本地忽略 | 只读 5 年离线回测基准库（`SHA-256: 307dff64...`）。`test_v4_spec_verification.py` 强断言其精确表行数（如 `etf_holdings_raw == 2852`），**严禁写入**。 |
| `data/v4_backtest_out/eval_summary_5y.json` | 本地忽略 | **隐藏测试依赖**：存在 `backtest_5y.db` 时，`test_v4_spec_verification.py:518,552,635` 硬依赖该 JSON，缺失将导致 pytest 失败。保留整个 `data/v4_backtest_out/`。 |
| `data/desktop.lock` | 本地忽略 | 1 字节 OS 锁文件，由 `desktop_runtime.py` 管理，**严禁手动删除**。 |
| `data/gjdjk.ico` | 本地忽略 | 被桌面快捷方式 `.lnk` 引用，**严禁删除**。 |
| `docs/GJDJK_v4.0_SPEC.md` | Git 追踪 | **不可变历史契约**：`test_v4_spec_verification.py:607-687` 对该文档执行 28+ 项字面量与精确计数断言，**严禁编辑**。 |
| `tests/fixtures/backtest_fixture.db` | Git 追踪 | 2.03 MB 冻结真实 CI 夹具库（`journal_mode=delete`, `SHA-256: cce73c61...`），**严禁覆写**。 |
| `web/vendor/echarts.min.js` | Git 追踪 | 1.03 MB 离线 ECharts 引擎（`SHA-256: e84270bd...`），`release_check.py` 强检其 `>500 KB` 且无外网 CDN。 |

---

## 6. Windows 环境、Git 行尾与本地运维注意事项

1. **必须使用 `.venv` Python**：始终用 `.\.venv\Scripts\python.exe`（Python 3.12.10）；系统 `python` 缺少 `pytest` 与 `pywebview`。
2. **Shell 是 Windows PowerShell 5.1**：不支持 `&&` / `||` 链式符，请用 `;` 并检查 `$LASTEXITCODE`；多行内联 Python 请用 `@' ... '@ | .\.venv\Scripts\python.exe -`。
3. **行尾统一规则（`.gitattributes` 与 `code_hash` 一致性）**：
   - `v5.0.1` 已新增 `.gitattributes`（`* text=auto eol=lf`、`*.bat text eol=crlf`、`web/vendor/echarts.min.js binary` 等），并将 `src/` 全部 44 个 `.py` 与 `config/` 全部 3 个 `.yaml` 统一为 LF，使本机源码、GitHub 源码与 Windows CI 便携版 ZIP 的 `code_hash` 保持三端一致（当前为 `3e8894eda2bac6ea`）。
   - 每次修改 `src/` 或 `config/` 后仍建议运行 `scripts/build_release.py --preflight` 复核 `code_hash`。
4. **用户本机计划任务实际时间 = `23:00`（非默认 `22:30`）**：
   - 本机已注册的 `GJDJK_DailyCheck` 实际运行时间为 **周一至周五 `23:00`**（`DaysOfWeek=62`），而 `开启晚间自动巡检.bat` 与 `src/autostart.py` 默认值为 `22:30`。
   - 测试任务计划程序时严禁碰触 `GJDJK_DailyCheck`（须使用隔离任务名如 `GJDJK_DailyCheck_Test` 并测试后删除）。
5. **不擅自打 Tag 或 `git push`**：除非用户明确要求，严禁 `git tag`、`git push` 或修改 GitHub 远端。
6. **维护与操作前检查进程**：触碰 `data/gjdjk.db` 或做备份前，先确认无 `pythonw.exe` / `GJDJK.exe` 进程运行。
7. **历史实盘元数据交互说明（已在 `v5.0.1` 根治，勿改历史 DB）**：`v5.0.0` 首次实盘启动（`2026-12-20 23:48:58`）因 `published_at_rule` 说明字段变更曾为 29 条 `2026-09-30` 北向行写入 `last_revised_at`（数值 100% 相同）。`v5.0.1` 已将 `src/northbound_sync.py` 改为仅比对北向语义字段，杜绝未来再产生伪修订；而既有的 `2026-12-20` 历史修订日志严禁删改，未传 `asof` 的 `tests/test_v462_post_review_tightening.py:624` 在 `etf_daily` 收录 `2026-12-21` 收盘后自动转绿（实盘 `/api/holdings` 始终正常显示 `8331.45`）。

---

## 7. 标准验收命令速查（PowerShell 5.1）

```powershell
# 1. Python 字节码编译 & 7 个前端 JS 语法检查
.\.venv\Scripts\python.exe -m compileall -q app.py src scripts tests
foreach ($f in @('app','client','holdings','journal','settings','sidecar','ui')) { node --check "web\$f.js" }

# 2. 发布前离线预检（核验 code_hash=3e8894eda2bac6ea、依赖锁定、V8 冒烟与资源）
.\.venv\Scripts\python.exe scripts/build_release.py --preflight

# 3. 应用离线冒烟自检（绝不生成 data/gjdjk.db）
.\.venv\Scripts\python.exe app.py --self-test

# 4. 离线单元与集成测试（tests/conftest.py 自动阻断非回环外联；Win11 下 1 条 POSIX os.kill 测试合法跳过）
.\.venv\Scripts\python.exe -m pytest --ignore=tests/e2e -q

# 5. 浏览器与 API 端到端测试（自动基于 mode=ro 备份隔离运行）
.\.venv\Scripts\python.exe -m pytest tests/e2e -q

# 6. 冻结双路径回放审计（需两个工程目录路径、同一静止 DB 副本与新输出目录）
.\.venv\Scripts\python.exe scripts/verify_frozen_replay.py --help

# 7. 查看本机定时巡检任务（只读，切勿改动）
Get-ScheduledTask -TaskName "GJDJK_DailyCheck" | Format-List TaskName, State, Triggers, Actions

# 8. （仅用户明确要求打包时）构建并自检 Win64 便携版 ZIP
.\.venv\Scripts\python.exe scripts/build_release.py --version v5.0.1
```
