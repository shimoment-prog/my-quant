# ETHUSDT 高斯通道突破加码参数研究

[交互比较](results/index.html) · [研究报告](results/report.html) · [主测试](results/main.csv) · [对照](results/controls.csv) · [15 组复盘](results/shortlist.csv)

沿用 [原版回测](../README.md) 的交易区间、资金与手续费。使用北京时间 2025-12-22 00:00 到 2026-12-22 00:00，结束点不含。原生 15 分钟成交价与标记价各自合成 30 分钟和 1 小时，读取预热 14 天。该预热对较长周期 1 小时的高斯初值影响可能更大。双触发按官方 1 分钟成交 K 线判定。

## 实验范围

- 高斯周期 100、144、200、250，极点 2、3、4，倍数 1.414。MACD 4C 沿用 DIF 12 / 26，CCI 沿用 20 和 ±200。
- 止盈 1R、1.5R、2R，DMI14 顺向领先至少 5、10、15 点，ADX14 严格大于 20、25、30，最小止损距离 0.3%、0.5%、0.8%。方向差取多单的 +DI 减 −DI，空单相反。
- 三个 K 线周期共 2,916 组。另允许 DI、ADX、距离下限分别关闭，增加 3,996 组。0 表示关闭对应过滤。所有筛选同时检查首单与加码，失败后继续等同方向的合格信号。
- 用关键 K 收盘到按跳动单位向外取整的止损价距离除以收盘价。另加严格小于 7%、8%、9%、10% 的重放供敏感性检查。每次都重新计算持仓和加码顺序。上限测试为观察主结果后新增。
- 每组 10,000 USDT 独立本金，400 USDT 固定保证金，10 倍杠杆，单边 0.05%，进场和止损分别计入 2 bp 不利滑点及价格向外取整。未模拟强平。止损较远的仓位可能无法持有至预设退出点。期末以收盘标记价估值，胜率按已平仓净损益。
- 前九个月和后三个月分界为北京时间 2026-09-22 00:00。两段各自以空仓起算，指标读入前序行情。分段和年度结果不可直接加总。筛选经过全年数据，未来表现仍待独立验证。

## 复现

在策略目录运行。主测试使用 NumPy 和 Numba，保留原版 Python 引擎生成重点案例。报告使用既有 strategy-backtest 和 Archify，产物只写入已忽略的目录。需要本地已下载的上一级 15m 行情。每次复现请使用新的报告输出目录或归档已有报告。

```sh
python3 -B sweep/minutes.py
/opt/anaconda3/bin/python -B sweep/grid.py
/opt/anaconda3/bin/python -B sweep/details.py
python3 -B sweep/audit.py
python3 -B sweep/audit.py --split
python3 -B sweep/reviews.py
python3 -B sweep/publish.py
python3 -B sweep/index.py
```
