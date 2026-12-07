# 双肯特纳通道 + DMI 逆势

回测与模拟交易使用 1 小时 K 线。默认参数为收盘价 EMA80、Wilder ATR80、橙轨 2.5 倍 ATR、蓝轨 3.5 倍 ATR、Wilder DMI14。回测配置、行情及结果位于 `1h/`。

## 入场和退出

| 规则 | 做多 | 做空 |
| --- | --- | --- |
| 基础 K | 收盘低于蓝色下轨 | 收盘高于蓝色上轨 |
| 关键 K | 收涨且收盘高于橙色下轨 | 收跌且收盘低于橙色上轨 |
| 关键 K 的 DMI | `+DI − (−DI) ≥ −15` | `−DI − (+DI) ≥ −15` |
| 止损 | 基础 K 至关键 K 的最低价 | 基础 K 至关键 K 的最高价 |

从基础 K 后的第一根开始找关键 K。同向重复触发保留首次基础 K，反向破蓝轨则切换等待方向。第一根符合形态的关键 K 收盘时确认 DMI。反向 DI 领先超过配置的上限时，清除本次信号并重新等待破蓝轨。

可在配置中加入 `"adx_strict_max": 45`，要求关键 K 的 ADX 严格低于 45。回测按关键 K 收盘入场，止盈按扣费前 1R 设置。持仓和平仓所在 K 跳过新信号，同根触及止盈止损时默认先计止损。模拟交易使用信号后的有效成交报价。

## 运行回测和核对

在本目录运行。示例配置使用币安 ETHUSDT 永续，UTC 2025-12-02 至 2026-12-02，本金 10,000 USDT，每笔保证金 400 USDT，杠杆 10 倍，单边手续费 0.05%。`dmi_length` 和 `max_adverse_di_points` 可在配置中修改。需要下载行情时，运行 `python3 -B fetch_data.py --request 1h/request-dmi.json`。

```sh
python3 -B strategy_adapter.py --request 1h/request-dmi.json --csv 1h/data/candles-1h.csv --output 1h/results-dmi/result.json
python3 -B audit_result.py --request 1h/request-dmi.json --result-dir 1h/results-dmi
python3 -B build_review.py --run-dir 1h --result-dir 1h/results-dmi
```

交易明细记录关键 K 收盘时的 DI 差和 ADX，信号日志同时记录未通过过滤的候选。下载与图表脚本使用相邻的 `my-work-skill/strategy-backtest`，生成图表的 Python 环境需带 Pillow。

原始 ETH 逆势对照配置为 `1h/request.json`。历史请求中省略 `dmi_length` 可复现原规则。行情、缓存与生成的报告保存在本地。
