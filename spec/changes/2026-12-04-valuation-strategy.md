# 2026-12-04 估值+超跌双层选股策略（010）

对应规格：[spec/current/010-valuation-oversold-strategy.md](../current/010-valuation-oversold-strategy.md)

## 变更内容

按 010 规格实现双层选股：估值组（PE/PB 自身历史 P10 分位，V3 无数据源未接入）AND
超跌组（回撤+反弹确认 / 20 日跑输 / 5 日恐慌，3 选 2），两层同时通过产生一条
`strategy:combo` 告警并邮件通知（24h 冷却，与指标类同为独立 throttle）。

| 文件 | 变更 |
| --- | --- |
| `utils/strategy_rules.py` | 新增：五条判定 + 组合判定纯函数、告警文案 |
| `models/stock_valuation.py` | 新增：`stock_valuation_history`（PE/PB 日频历史）与 `stock_strategy`（判定快照）两表模型 |
| `models/stock_monitor.py` | `_check_strategy` 挂进 `check_and_alert` 第 4.5 步；`VAL_COOLDOWN_HOURS` 独立冷却器 |
| `views/stock_orders.py` | 新增 `/strategy` 页面（分页/搜索/KPI/五点命中指示器） |
| `templates/strategy_list.html` | 新增页面模板；`base.html` 侧栏「选股策略」+ 徽标 |
| `config.py` | 新增 `VAL_*` 14 个配置项（已登记 PROJECT_WIKI） |
| `database.py` | 两张新表幂等建表；`user_notify_pref` 补 `notify_strategy`（DEFAULT 1） |
| `utils/alarm_rules.py` | `ALARM_TYPE_STRATEGY = 'strategy'` |
| `models/account_settings.py` / `templates/account.html` | 新增「选股策略」通知开关 |
| `templates/recent_alarms.html` | 告警历史识别 strategy 类型徽标 / 筛选 chip / 图标 |
| `app.py` / `models/stock_alarm.py` | 侧栏徽标 `count_recent_strategy` |
| `tests/test_strategy_rules.py` | 新增 31 条纯函数单测 |

## 关键口径（与 010 一致）

- 估值组前置门槛：历史不足 250 交易日整组判 False（冷启动期预期行为，页面显示「历史不足」）。
- S1 低点取雪球 `low52w`（010 §8-4 口径 a）；全球标的按 `stock_code` 前缀（非 SH/SZ）判定。
- S3 按 5 日累计口径：`ret_5d <= -kσ`，σ 为不含当前窗口的过去 60 个 5 日滚动收益标准差。
- S2 复用 006 的基准机制（`_current_bench_code` / `stock_bench_kline`）。

## 二次补充（同日）：估值历史回补

冷启动问题（上线第一年估值组不通过）通过回补解决：雪球 K 线端点自带每日
`pe/pb/pcf/market_capital` 序列，`backfill_valuation.py`（根目录 CLI）按代码去重
批量拉取写入 `stock_valuation_history`（默认 750 交易日，幂等 upsert、NULL 不覆盖）。

- `models/stock_valuation.py`：`split_snowball_kline` 解析器、`backfill_rows` 分块批量写、
  `backfill_from_snowball`；`upsert` 改为 COALESCE 语义（日常刷新不抹掉回补数据）
- `database.py`：`stock_valuation_history` 补 `pcf` / `market_capital` 列（V3 数据预留）
- `tests/test_valuation_backfill.py`：解析器 5 条单测
- 运行：`/opt/src/flask-stock/stockvenv/bin/python backfill_valuation.py [--code SH600519] [--days 750] [--sleep 1]`

## 已知限制（更新）

- V3（市值/经营现金流）**数据已入库但判定规则未接入**，估值组仍为 PE/PB 两条全中（2/2）。
- 回补依赖雪球 Token（`XUEQIU_TOKEN`）；单只失败不中断整批，退出码 2 提示有失败项。
- `VAL_PANIC_K=2.0` 为调优参数，回测后可调。
