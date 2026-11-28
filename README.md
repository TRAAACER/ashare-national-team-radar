# A股国家队宽基 ETF 动向监控雷达 · A-Share National Team ETF Radar

[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform Windows 11](https://img.shields.io/badge/Platform-Windows%2011-0078D6?logo=windows11&logoColor=white)](#快速开始windows-11)
[![License MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)
[![Zero Background](https://img.shields.io/badge/Daemon-Zero%20Background%20(0%20MB)-0EA5E9)](#为什么做这个项目本项目纯粹vibe-coding出来的由gemini-4-neon和gpt-6-pro-共同完成分享出来给大家省省token有问题可以提issue)

面向 A 股个人投资者与量化复盘爱好者的本地化 **宽基 ETF 资金流（申购/赎回）与“国家队”（中央汇金、国新投资、中国诚通等类平准基金）动向监测桌面应用（v4.0）**。

> **A-Share National Team ETF Radar (`ashare-national-team-radar` v4.0)** — A local, zero-background Windows 11 desktop monitor tracking 5 years of China A-share broad-based ETF share creation/redemption flows (CSI 300 / SSE 50 & 180 / CSI 500 / CSI 1000 / ChiNext / STAR 50 / CSI A500 / SOE) and estimating Central Huijin / National Team market-stabilization activity via the unified `V4_LOCKED` conservation-inventory engine, Point-in-Time dual anchors (`Top-10 + cyrjg`), 9-scenario envelopes, and non-endogenous dual-anchor thresholds.

> [!WARNING]
> **免责声明（Disclaimer）**：本项目所有行情、官方净值、份额、前十大持有人、持有人结构及公告数据均来自上交所、深交所及公开财经信息平台。模型输出的“疑似国家队估算中心与 9 情景区间”“异常信号强度”及定性结论均仅刻画**可由一级市场份额净申赎观测到的公开量化推演**，不代表包含二级市场直接扫货在内的全部真实成交现金流，**仅用于数据监测与个人复盘研究，不构成任何投资建议或买卖依据**。股市有风险，决策请独立判断。

---

## 为什么做这个项目？（本项目纯粹vibe coding出来的，由Gemini 4 neon和GPT 6 PRO 共同完成，分享出来给大家省省token，有问题可以提issue）

相比常见的“只看单日沪深300成交额”或“拿全部宽基净申赎直接当国家队”的粗糙脚本，**GJDJK v4.0** 重点解决了 5 个实战痛点：

1. **零云服务器、零外部数据库、零后台常驻（0 MB 空闲内存）**
   - 借助 Win11 原生任务计划程序，每晚 **22:30** 等沪深交易所公布当日官方 ETF 份额后自动静默跑一次核实（几秒退出，不驻留托盘）；若当晚关机错过，**下次开机联网后自动补跑**。
   - 仅在 **官方份额已核实（`VERIFIED`）出现重大异动**、**新官宣公告** 或 **数据源故障** 时，弹出 `600px` 宽、置顶、必须手动关闭的浅色提醒卡片（并支持飞书 / 企业微信 / Server酱 / PushPlus / 自定义 Webhook 推送）。
   - 平时双击 `启动国家队监控.vbs`（或便携版 `GJDJK.exe`）打开独立浅色桌面看板，点右上角 `×` 优雅落盘并彻底退出进程。
2. **统一 `V4_LOCKED` 守恒库存引擎 + 官方 NAV 精确拆合份**
   - 覆盖沪深双所 8 大宽基方向共 **31 只宽基与国新央企 ETF** 及 **9 条基准指数**（含专为 `510180` 增配的上证 180 `000010`），严格 12 只中央汇金核心池 `VERIFIED` 完备性硬门控；
   - 接入官方日频单位净值 `NAV` 与复权涨跌幅，以精确折算因子叠加份额同向确认识别拆合份（大额现金分红与暴涨日零误报）；
   - 逐日严格满足物理守恒 $0 \le L_t \le H_t \le U_t \le S_t$，融合 **同精确指数对照残差**、**对称真实申赎-成交效率 $E$**、**相对流冲击强度** 与 **严格因果 `t-1` 双向逆周期位置**，输出统一估算中心与 **真实 9 情景稳健区间**（跨零大额分歧显式输出 `UNCERTAIN` 拒判单边方向）。
3. **时点一致（Point-in-Time）双锚点底牌：实名 Top-10 + 后实名 `cyrjg` 机构结构**
   - 分级清洁白名单区分 `Tier A 汇金` / `Tier B 政策国家队` / `B_CANDIDATE 观察候选（北京诚旸投资，独立归档不入主估算）` / `Tier C 社保养老`，完整保留同名持有人（主键含 `holder_rank`），自动覆盖近 12 期至 `2020-12-31`；
   - 针对 2026 年起披露口径切换，自动接入东财 `cyrjg` 持有人结构作为官方第二锚点，自动区分联接基金口径并计算跨标的同口径直持/宽口径机构上界；报告披露日的状态重放修订单列展示，绝不计入当日交易。
4. **固定权重五维信号灯 + 无内生性 `t-1` 双锚标尺**
   - 五维信号灯恒定权重 `35% / 20% / 15% / 15% / 15%`（永不重归一化），综合强度分采用**方向感知聚合（反向亮灯显式扣分）**；第 4 维锁定为 5 年配对实证胜率最高的 **真实申赎-成交效率 $E$**，原尾盘 30 分脉冲升级为仅按 12 核金额加权的 **0% 权重独立扩展角标**；
   - 双锚标尺严格取前日总规模 $A_{\text{prev}}$ 与滚动 120 日稳健 MAD，默认锁定 **`b_s = 0.65%`（温和线 `0.26%`）**，设置页支持 `0.60% / 0.65% / 0.70%` 一键切换并自动重算。
5. **默认 5 年全景复盘档案 + 数据源自动健康巡检**
   - 默认拉满 **5 年（`1,250` 交易日，可调 `30~1,300`）** 全跨度历史，趋势图支持 `30日 / 60日 / 半年 / 1年 / 3年 / 5年` 切换与 ECharts `dataZoom` 缩放，8 大宽基支持「国家队估算 / 全池净申赎」一键切换，每日日志支持分页加载、永久保存的个人复盘笔记与 5 年全量 **Markdown / CSV** 无截断导出；
   - 4 月初年报 / 9 月初半年报双锚点自动追更；连续 ≥2 天份额缺失或同步报错自动弹出橙红色数据源异常预警卡片。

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
.\.venv\Scripts\pip.exe install -r requirements.txt
```
- **打开桌面看板**：双击 `启动国家队监控.vbs`
- **开启/关闭每晚 22:30 自动定时巡检**：双击 `开启晚间自动巡检.bat` / `关闭自动巡检.bat`
- **命令行用法**：
  ```powershell
  .\.venv\Scripts\python.exe app.py                   # 打开独立桌面看板
  .\.venv\Scripts\python.exe app.py --scheduled-check # 执行一次盘后定时巡检并退出（0 MB 驻留）
  .\.venv\Scripts\python.exe app.py --sync-only       # 命令行立即同步并打印结果
  .\.venv\Scripts\python.exe app.py --self-test       # 快速冒烟自检（含 V8 真实成交额解密验证）
  .\.venv\Scripts\python.exe -m pytest -v             # 运行全量自动化回归测试（47 项）
  ```

---

## 详细规格与开发交接

- 完整量化算法与系统重构锁定规格书：[docs/GJDJK_v4.0_SPEC.md](docs/GJDJK_v4.0_SPEC.md)
- 产品红线、架构全景与运维交接文档：[PROJECT_HANDOFF.md](PROJECT_HANDOFF.md)

## 关键词（Keywords）

`A股` · `国家队` · `中央汇金` · `宽基ETF` · `沪深300ETF` · `ETF净申赎` · `类平准基金` · `资金流监控` · `akshare` · `Win11桌面应用` · `A-Share` · `China ETF Flow` · `Central Huijin`

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
