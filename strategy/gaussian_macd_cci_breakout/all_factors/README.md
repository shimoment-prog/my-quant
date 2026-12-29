# ETHUSDT 永续 · 高斯通道、MACD 4C、CCI、DMI 与 ADX

[主排名与账户资金变化](results/index.html) · [重点组合逐笔 K 线](results/trades.html) · [研究结论](results/report.html) · [22 组数据](results/selected.csv) · [逐笔账单](results/trade-ledger.csv)

北京时间 2021-12-22 00:00 至 2026-12-22 00:00，结束时刻不含。预热 14 天。沿用[上一轮](../no_dmi/README.md)原生 15 分钟 K 线，合成 30 分钟和 1 小时图。每组初始 10,000 USDT，目标保证金 400 USDT，杠杆 10 倍。单边手续费 0.05%，开仓和止损各计 2 基点不利滑点，止盈按目标价。净利润为期末标记价权益减本金，净胜率只统计已平仓净额。回撤按每根收盘标记价权益计算。分年按每年 12 月 22 日零点切分，持仓延续。

## 策略和搜索范围

| 参数 | 取值 |
| --- | --- |
| K 线 | 15 分钟、30 分钟、1 小时 |
| 高斯周期 / 极点 / 倍数 | 100、144、200、250 / 2、3、4 / 1、1.414、2 |
| MACD 快慢线 | 8/21、12/26、19/39 |
| CCI 周期与阈值 | 10、14、20、30，±100、±150、±200、±250 |
| 顺向 DI 差下限 / ADX 下限 | 5、10、15 / 20、25、30 |
| 止损距离下限 / 止盈 | 0.3%、0.5%、0.8% / 1R、1.5R、2R |

首单和加码都在关键 K 收盘时过滤。多单要求高斯中轨上升，阳线收盘严格超过上轨，DIF 为正且增大，CCI 为正、上升且不超过阈值。正 DI 减负 DI 达到下限，ADX 严格超过下限。空单价格和动量条件反向，使用负 DI 减正 DI，ADX 判断保持不变。DMI 和 ADX 使用 Wilder 14 周期。

首单止损取关键 K 中轨。前单平仓当根或之后，CCI 要先越过同方向极值，再次满足全部入场条件才可加码，止损取同侧外轨。每轮最多加码三次，任意时刻只持有一笔，加码止损后结束本轮。参考止损距离严格小于 8%。同根双触发用分钟数据确认顺序，仍有歧义按止损优先。已计资金费率，其中 2,036 个早期结算价取同期标记价开盘值估算。未模拟延迟、盘口、强平。

## 对照和复核

- [全部组合](results/grid.csv) 共 46,656 × 9 组。每组独立重跑连续五年、仅首单、前四年和最后一年。年度净额与从空仓单独重跑的结果可以不同。
- [九种过滤条件逐组对比](results/paired.csv) · [上轮五组](results/last-round.csv) · [初版五组复核](results/previous.csv) · [无 CCI 两组加回 CCI](results/no-cci.csv)。上轮组号对应 no_dmi。九次配对共享同一套基准参数，不能当作独立样本。
- [单项参数变化](results/sensitivity.csv) · [附近周期与分别开关过滤](results/robustness.csv)。后者在选出三组后补做，0 表示关闭，未参与主排名。补测结果仍使用相同历史。
- [前四年盈利前 50](results/train_net-top50.csv) · [前四年胜率前 50](results/train_wr-top50.csv)。末年从初始本金和空仓启动，保留历史指标。五年选出的组合使用过末年数据，仍需新行情验证。

## 复现

在本目录运行。需保留 five_year 行情和结果、no_cci 分钟缓存和入选组、no_dmi 参数结果。主程序依赖 NumPy、Numba 和 pandas。研究文稿使用本次结果，修改参数后需同步复核。行情和报告沿用仓库忽略规则。

```sh
/opt/anaconda3/bin/python -B grid.py
/opt/anaconda3/bin/python -B shortlist.py
/opt/anaconda3/bin/python -B robustness.py
/opt/anaconda3/bin/python -B independent.py
python3 -B trades.py
python3 -B report.py
node "$HOME/.agents/skills/archify/bin/archify.mjs" finalize explainer results/candidate.archify.md results/report.html --json
python3 -B audit_pages.py
```
