# ETHUSDT 高斯突破策略 · 五年复核

[五组收益与账户曲线](results/index.html) · [Archify 研究报告](results/report.html) · [五年汇总](results/summary.csv) · [分年统计](results/annual.csv) · [含加码账单](results/trade-ledger.csv) · [仅首单账单](results/trade-ledger-base.csv)

沿用[上一轮参数研究](../sweep/README.md)中五组止损距离严格小于 8% 的参数。北京时间 2021-12-22 00:00 至 2026-12-22 00:00，结束点不含。每年 12 月 22 日零点以账户权益分段，期间保留跨年持仓、指标与加码状态。最后一年用于选参。过去四年只能帮助复核历史适应性，未来表现有待新数据验证。

| 逐笔复盘 | K 线 | 高斯周期 / 极点 | 目标 | 顺向 DI 差 ≥ | ADX > | 参考止损距离 ≥ |
| --- | --- | --- | --- | --- | --- | --- |
| [01](results/cases/01/results/review/review.html) | 15m | 250 / 3 | 1R | 15 | 30 | 0.5% |
| [02](results/cases/02/results/review/review.html) | 30m | 144 / 4 | 1R | 10 | 30 | 0.5% |
| [03](results/cases/03/results/review/review.html) | 15m | 250 / 4 | 1R | 15 | 30 | 0.3% |
| [04](results/cases/04/results/review/review.html) | 15m | 200 / 4 | 2R | 15 | 20 | 0.5% |
| [05](results/cases/05/results/review/review.html) | 1h | 100 / 4 | 1R | 10 | 30 | 0.3% |

## 计算口径

- 每组独立本金 10,000 USDT，每笔目标保证金 400 USDT，杠杆 10 倍，数量向下取整。单边手续费 0.05%，进场与止损各计 2 bp 不利滑点。关键 K 收盘作为参考价，止盈按目标价触价成交。每段趋势首单之后最多再入场三次，同一时间只持有一笔。仅首单对照重新独立运行。
- 预热 14 天。按原生 15 分钟 K 线合成 30 分钟与 1 小时。成交价判断入场和离场，标记价计算每根收盘权益与回撤。标记价月档的缺口用日档补充，2023-11-10 03:30 至 04:15 UTC 时段以 45 根官方 1 分钟标记价重建三根 15 分钟 K 线。
- 使用全部 5,478 个时点的历史资金费率。其中 2,036 个早期结算标记价用同一时点的 15 分钟标记价开盘价估算。成交价双触发用官方分钟成交 K 线判断，第 02 组 188 号交易及仅首单对照的同一笔交易仍无法判定先后，均按止损优先。
- 胜率只计算已平仓的净盈亏，期末净额含未平仓浮盈亏及已发生的费用。分年胜率按平仓 K 线起始时间归属，分年净额按权益差额。汇总页的曲线显示北京时间零点权益，逐笔报告按 UTC 日终展示。未模拟延迟、排队、保证金追加或交易所强平。

## 复现

在策略根目录执行。依赖上一轮生成的 15m/data 参考数据、sweep/results/cases 中的五组配置和一年对照结果，以及本机的 strategy-backtest 和 Archify。运行脚本需要 Python 3、NumPy 和 Numba。缓存和报告按仓库的忽略规则保留在本地。

```sh
python3 -B five_year/data/download.py
/opt/anaconda3/bin/python -B five_year/run.py
python3 -B five_year/audit.py
python3 -B five_year/reviews.py
python3 -B five_year/publish.py
```

独立核算会核对每次进出场、资金费、连续账户权益、分年统计和最大回撤。按合并账单中的组号和交易编号可定位到每组复盘。合并 CSV 仅作逐笔核验，各组同时独立运行，不能视作一个共享账户的收益。
