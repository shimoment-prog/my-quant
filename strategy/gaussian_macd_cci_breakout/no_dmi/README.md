# ETHUSDT 永续 · 高斯通道 + MACD 4C + CCI

[筛选参数和查看资金变化](results/index.html) · [23 组逐笔交易与 K 线](results/trades.html) · [研究结论](results/report.html) · [全部参数 CSV](results/grid.csv) · [逐笔 CSV](results/trade-ledger.csv)

北京时间 2021-12-22 00:00 至 2026-12-22 00:00，结束时刻不含，另预热 14 天。与[上轮](../no_cci/README.md)共用币安 ETHUSDT 永续数据。首单和加码都使用原始 CCI 规则，完全移除 DMI 与 ADX 过滤。不同实验的组号独立分配，请按参数对比。

## 信号

- 高斯通道用 HLC3 和真实波幅分别滤波。多单要求中轨向上，阳线收盘超过上轨，MACD 4C 的 DIF 为正且上升，CCI 为正且上升且不超过正阈值。空单反向。CCI 采用 HLC3、简单平均和平均绝对偏差，系数 0.015。
- 同向趋势内首根合格 K 线收盘开首单，止损设在中轨。平仓当根或以后，若方向不变，先等多单 CCI 严格超过正阈值，或空单 CCI 严格低于负阈值，再等后续 K 线重新满足全部条件。账单记录这一段首次越界的收盘时间。加码止损设在同侧外轨，每次平仓后重新等极值。加码触发止损后结束本轮。每轮最多加码三次，每次最多持有一单。
- 每组独立本金 10,000 USDT，每单目标保证金 400 USDT，10 倍杠杆。关键 K 收盘定参考价和目标 R，止损距离达到下限且严格小于 8%。价格步长 0.01，数量向下取整到 0.001 ETH。单边手续费 0.05%，进场和止损各计 2 基点不利滑点，止盈按触发价成交。未模拟延迟、盘口和强平。
- 175,296 根原生 15 分钟 K 线合成 30 分钟和 1 小时图。2,629,440 根分钟成交 K 线用于判定同根止损止盈先后，同分钟无法区分时止损优先。分钟合成价格有 6 根与原生 15 分钟数据存在差异，指标按原生数据计算。采用 5,478 次历史资金费率，2,036 个早期结算标记价用同期标记价开盘值估算。
- 净盈亏按期末权益减去本金，含未平仓浮盈亏。胜率按已平仓净额计算。回撤用每根收盘标记价权益，资金曲线按北京时间零点取样。连续年度采用每年 12 月 22 日零点的权益差额。

## 参数及对照

| 项目 | 取值 |
| --- | --- |
| 周期 | 15 分钟、30 分钟、1 小时 |
| 高斯周期、极点、倍数 | 100 / 144 / 200 / 250，2 / 3 / 4，1 / 1.414 / 2 |
| MACD 快慢线 | 8/21、12/26、19/39 |
| CCI 周期与对称阈值 | 10 / 14 / 20 / 30，±100 / ±150 / ±200 / ±250 |
| 止盈、止损距离下限 | 1R / 1.5R / 2R，0.3% / 0.5% / 0.8% |

共 46,656 组，每组另跑只做首单、前四年、末年三个独立账户。只做首单会改变后续开仓机会。前四年与末年从空仓起算，指标保留历史，结果不能直接相加。按前四年盈利排名选前 50 组，末年有 20 组盈利。按前四年胜率排名选前 50 组，末年有 14 组盈利。全样本最优参数包含末年数据，仍有过拟合风险。

- [含 CCI 的原五组关闭 DMI 与 ADX](results/previous.csv) 保持其他指标、资金和风险设置不变。
- [上轮两组换用 CCI 20、±200](results/last-round.csv) 同时改变加码条件和入场过滤。
- [固定高斯及动量参数，比较九组退出设置](results/exits.csv) · [四个候选逐项调整](results/sensitivity.csv) · [重点参数](results/selected.csv)
- [前四年净利前 50](results/train_net-top50.csv) · [前四年胜率前 50](results/train_wr-top50.csv)

## 复现

需保留本地 five_year/data、five_year/results/details.json、no_cci/results/selected.json 和 no_cci/results/minutes.{json,npy}。行情和报告沿用仓库忽略规则。本目录下运行以下命令，主计算使用含 NumPy、Numba 的 Python 环境。independent.py 独立核对重点组的逐笔交易、资金曲线和汇总数据。研究结论适用于本次数据与参数，改动后需复核文案和筛选条件。

```sh
/opt/anaconda3/bin/python -B grid.py
python3 -B shortlist.py
python3 -B independent.py
python3 -B report.py
python3 -B trades.py
python3 -B conclusions.py
node "$HOME/.agents/skills/archify/bin/archify.mjs" finalize explainer results/candidate.archify.md results/report.html --json
```
