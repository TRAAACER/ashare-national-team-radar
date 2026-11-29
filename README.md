# A股国家队宽基 ETF 动向监控雷达 · A-Share National Team ETF Radar

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform Windows 11](https://img.shields.io/badge/Platform-Windows%2011-0078D6?logo=windows11&logoColor=white)](#快速开始windows-11)
[![License MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)
[![Zero Background](https://img.shields.io/badge/Daemon-Zero%20Background%20(0%20MB)-0EA5E9)](#为什么做这个项目本项目纯粹vibe-coding出来的由gemini-4-neon和gpt-6-pro-共同完成分享出来给大家省省token有问题可以提issue)

面向 A 股个人投资者与量化复盘爱好者的本地化 **宽基 ETF 资金流（申购/赎回）与“国家队”（中央汇金、国新投资、中国诚通等类平准基金）动向监测桌面应用（v4.2.0）**。

> **A-Share National Team ETF Radar (`ashare-national-team-radar` v4.2.0)** — A local, zero-background Windows 11 desktop monitor tracking 5 years of China A-share broad-based ETF share creation/redemption flows (CSI 300 / SSE 50 & 180 / CSI 500 / CSI 1000 / ChiNext / STAR 50 / CSI A500 / SOE) and estimating Central Huijin / National Team market-stabilization activity via a unified two-layer decision & causal multi-day wave regime architecture: Layer 1 `V4_LOCKED_wcap` conservation-inventory accounting + Layer 2 independent direction, evidence, and anti-whipsaw wave regime engine (`WaveRegimeTracker`, strict adjacent-day 17-ETF control pool `R_ff`, cross-group deduplicated 12-core pulse, `<5%` 3-stage new-channel candidate branch, direction/scope-verified official entity events, zero next-day flips, and unified `decision` governing alerts, dashboard, stats, and exports).

> [!WARNING]
> **免责声明（Disclaimer）**：本项目所有行情、官方净值、份额、前十大持有人、持有人结构及公告数据均来自上交所、深交所及公开财经信息平台。模型输出的“疑似国家队估算中心与 9 情景参数敏感性区间”“异动共振强度”及方向定性均仅刻画**可由一级市场份额净申赎观测到的公开量化推演**，不代表包含二级市场直接扫货在内的全部真实成交现金流，**仅用于数据监测与个人复盘研究，不构成任何投资建议或买卖依据**。股市有风险，决策请独立判断。

---

## 为什么做这个项目？（本项目纯粹vibe coding出来的，由Gemini 4 neon和GPT 6 PRO 共同完成，分享出来给大家省省token，有问题可以提issue）

相比常见的“只看单日沪深300成交额”或“拿全部宽基净申赎直接当国家队”的粗糙脚本，**GJDJK v4.2** 重点解决了 6 个实战痛点：

1. **零云服务器、零外部数据库、零后台常驻（0 MB 空闲内存）**
   - 借助 Win11 原生任务计划程序，每晚 **22:30** 等沪深交易所公布当日官方 ETF 份额后自动静默跑一次核实（几秒退出，不驻留托盘）；若当晚关机错过，**下次开机联网后自动补跑**。
   - 仅在 **官方份额已核实（`VERIFIED`）出现重大异动**、**新官宣公告** 或 **数据源故障** 时，弹出 `600px` 宽、置顶、必须手动关闭的浅色提醒卡片（并支持飞书 / 企业微信 / Server酱 / PushPlus / 自定义 Webhook 推送，失败通道自动 Outbox 幂等重试）。
   - 平时双击 `启动国家队监控.vbs`（或便携版 `GJDJK.exe`）打开独立浅色桌面看板，点右上角 `×` 优雅落盘并彻底退出进程。
2. **双层量化引擎（Layer 1 守恒库存核 + Layer 2 独立方向引擎）与三维呈现**
   - **Layer 1 守恒记账基准（`V4_LOCKED_wcap`）**：覆盖 8 大宽基 **31 只 ETF** 及 **9 条基准指数**（含 `000010` 上证 180），官方日频 `NAV` 精确拆合份（5 年实证 15/15 全命中，大额分红与暴涨日零误报），逐日严格满足物理守恒 $0 \le L_t \le H_t \le U_t \le S_t$，输出条件估算中心与 **9 情景参数敏感性区间**；
   - **Layer 2 独立方向、统一终判与因果多日波段状态机（`direction_engine.py`, v4.2.0）**：零额外交易所请求复用全市场份额维护 **17 只精选核实对照 ETF**，独立融合 **未截断自由流通对照残差 `R_ff`**、**12 核跨宽基组去重同步脉冲**、**`E >= 0.15` 散户混战底线否决阀** 与 **方向+范围双匹配的官方事件短窗**，并引入严格零前视 **多日波段状态机与防隔日翻脸滞回（`WaveRegimeTracker`）**——单日反向脉冲先标 `WAVE_PULLBACK`（波段内回吐/反抽）观察且不弹反向告警，仅当官宣匹配、连续 ≥2 日反向推进或单日 ≥3×强线打穿 5 日累计时才确认波段切换（5 年 1,249 个核实日隔日反转 **`42 → 0`** 次，审计季频买盘精确率 **`44.85% → 56.16%`**，强护盘召回保持 **`21/21 = 100%`**）；
   - **三维前端呈现**：清晰拆分为「① 观测净申赎与数据质量」「② 国家队七态证据徽章、多日波段背景胶囊与统一终判方向」「③ 条件估算中心与 9 情景参数敏感性区间」。
3. **`<5%` 低基数三阶段新通道分支 + 零成本池外宽基雷达**
   - 保留单 ETF 弱通道防误报守卫（`weak_cap = 2.5x`），同时对全部 `w_prior < 5%`（覆盖首次出现 `h0=0` 与低基数 `0<r0<5%`）增加旁路三阶段新通道分支：同精确指数 ≥2 家不同发行人同步放量冲击 + `E >= 0.15` + 核心波段共振或已执行官方 ETF 事件时并列输出候选估算（5 年消融捕获首次建仓 `+169.4亿` + 低基数 `+41.5亿`，`A500` 2025 年末误报 `0.0亿`）；
   - 复用全市场 1,720 只 ETF 份额回包在首屏旁路展示**池外宽基异动观察卡片**（过滤行业主题 ETF，不并入国家队金额）。
4. **严格 PIT 双锚底牌 + 官方主体事件源 + 季频抵消率与联接持仓**
   - 分级清洁白名单区分 `Tier A 汇金` / `Tier B 政策国家队` / `B_CANDIDATE（北京诚旸投资·诚通旗下平台，独立归档不入主估算）` / `Tier C 社保养老`，接入东财 `JJGG` 精确公告披露日与因果停牌/折算校验；
   - `STRUCT_ONLY` 下拆出 **实名锚 / 结构锚双时钟** 并解除通道退出锁死；底牌页新增东财 `gmbd` 同季总申赎**双边抵消率 `K/C`** 与 **联接基金季频持仓**；
   - 每日增量轮询 **证监会首页（`c100028`）+ 中国国新 + 中国诚通** 官方主体事件并内置可审计历史种子 `config/policy_events_seed.yaml`，严格解析主体/资产范围（区分股票与 ETF）/动作/阶段（已执行 vs 计划/否定）。
5. **固定权重五维信号灯 + 无内生性 `t-1` 双锚标尺**
   - 五维信号灯恒定权重 `35% / 20% / 15% / 15% / 15%`（永不重归一化），综合「异动共振强度」采用方向感知聚合；第 4 维定位为「一级集中度参考（散户否决参考）」，尾盘 30 分脉冲保持 12 核金额加权的 **0% 权重独立角标**；
   - 双锚标尺按完整预期池计算前日总规模 $A_{\text{prev}}$ 与滚动 120 日稳健 MAD，默认锁定 **`b_s = 0.65%`（温和线 `0.26%`）**，设置页支持 `0.60% / 0.65% / 0.70%` 一键切换重算（并发占锁安全返回 `409 Conflict` 防失步）。
6. **默认 5 年全景复盘档案 + 冻结真实夹具 CI 门控**
   - 默认拉满 **5 年（`1,250` 交易日，可调 `30~1,300`）** 全跨度历史，历史日期切换严格截断趋势与窗口统计至 `as_of`，支持永久保存的个人复盘笔记与 5 年全量 **Markdown / CSV** 无截断导出；
   - 内置 `<2 MB` 冻结真实数据夹具与锁定依赖 `requirements-lock.txt`，每次 `push / PR` 自动运行全量回归测试（**82/82 通过**）。

---

## 快速开始（Windows 11）

### 方式一：直接下载免安装便携版（推荐，无需装 Python）
1. 前往 **[Releases 最新版本页面](https://github.com/TRAAACER/ashare-national-team-radar/releases/latest)** 下载 `ashare-national-team-radar-v*-win64.zip`；
2. **完整解压**到本地固定目录（例如 `D:\GJDJK`）；
3. 双击 **`GJDJK.exe`** 打开独立浅色桌面看板（首次运行自动回填近 5 年 `1,250` 个交易日历史行情、官方净值与沪深官方份额，约 2 分钟；后续每日增量仅需数秒；点右上角 `×` 关窗即彻底退出，零后台占用）；
4. 双击 **`开启晚间自动巡检.bat`**（或在界面「提醒与设置」页开启），每晚 **22:30** 交易所公布份额后自动静默核实，关机错过下次开机自动补跑。

### 方式二：源码运行（Python 3.12+）
```powershell
git clone https://github.com/TRAAACER/ashare-national-team-radar.git
cd ashare-national-team-radar
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements-lock.txt
```
- **打开桌面看板**：双击 `启动国家队监控.vbs`
- **开启/关闭每晚 22:30 自动定时巡检**：双击 `开启晚间自动巡检.bat` / `关闭自动巡检.bat`
- **命令行用法**：
  ```powershell
  .\.venv\Scripts\python.exe app.py                   # 打开独立桌面看板
  .\.venv\Scripts\python.exe app.py --scheduled-check # 执行一次盘后定时巡检并退出（0 MB 驻留）
  .\.venv\Scripts\python.exe app.py --sync-only       # 命令行立即同步并打印结果
  .\.venv\Scripts\python.exe app.py --self-test       # 快速冒烟自检（含 V8 解密、对照池与事件种子验证）
  .\.venv\Scripts\python.exe -m pytest -v             # 运行全量自动化回归测试（82 项）
  ```

---

## 详细规格与开发交接

- v4.0 底层锁定规格与参数契约：[docs/GJDJK_v4.0_SPEC.md](docs/GJDJK_v4.0_SPEC.md)
- v4.1 双层架构全景、实证对比与运维交接文档：[PROJECT_HANDOFF.md](PROJECT_HANDOFF.md)

## 关键词（Keywords）

`A股` · `国家队` · `中央汇金` · `宽基ETF` · `沪深300ETF` · `ETF净申赎` · `类平准基金` · `资金流监控` · `akshare` · `Win11桌面应用` · `A-Share` · `China ETF Flow` · `Central Huijin`

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
