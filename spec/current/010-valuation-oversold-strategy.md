# 010 估值+超跌双层选股策略（Valuation + Oversold Screen）

**状态**：**已实现**（V3 数据源除外，见 §8-3）　|　**实现日期**：2026-12-04
**实现**：`utils/strategy_rules.py`（判定纯函数）、`models/stock_valuation.py`（估值历史 + 策略快照两表）、
`models/stock_monitor.py`（`_check_strategy` 挂监控轮次）、`views/stock_orders.py`（`/strategy` 页面）、
`templates/strategy_list.html`、`config.py`（`VAL_*`）、`database.py`（建表 + `notify_strategy` 迁移）、
`utils/alarm_rules.py`（`ALARM_TYPE_STRATEGY`）、`models/account_settings.py`（通知开关）、
`tests/test_strategy_rules.py`（31 条纯函数单测）、
`backfill_valuation.py`（估值历史回补 CLI，2026-12-04 二次补充）
**最后更新**：2026-12-04　①两组关系 = **AND**；②S3 口径 = **5 日累计跌幅**；③已对照项目现状完成勘察，5 个待定项落定（见 §8、§9）
**来源**：用户提供的选股规则截图（估值.jpg）
**定位**：纯规则判定文档，为后续实现提供精确逻辑依据

---

## 1. 策略概述

双层过滤选股：**长期估值便宜 AND 短期超跌反弹** 同时成立才入选（2026-12-04 用户已确认 AND 关系，不做可配置开关）。

```
入选 = 长期估值条件组(3选2) AND 短期超跌反弹条件组(3选2)
```

设计意图：第一层保证"买得便宜"（估值安全边际），第二层保证"跌过头且已止跌"
（避免接飞刀，用反弹确认入场时机）。

## 2. 术语

| 术语 | 含义 |
| --- | --- |
| P10 分位 | 指标在自身历史序列中的第 10 百分位数；"处于最便宜 10% 区间"即 `当前值 <= 历史P10` |
| 估值历史 | 个股 PE/PB/PCF 的日频历史序列；**至少 1 年**（约 250 个交易日）才参与估值层判定 |
| PE | 市盈率（建议 TTM 口径，需数据源确认） |
| PB | 市净率（最新报告期） |
| PCF | 市值/经营现金流比率（Price to Operating Cash Flow） |
| 52 周高点 | 近一年（约 250 个交易日）行情最高价 |
| 全球标的 | `stock_code` 前缀非 `SH`/`SZ` 的标的（如 `HK00700`、美股符号），见 §8 |
| 对应大盘指数 | 复用 006 的基准机制：`resolve_bench_code()`，默认沪深300 `SH000300`，见 §8 |

## 3. 第一层：长期估值条件（3 个满足至少 2 个）

**前置门槛**：估值历史不足 1 年的股票，整组判 false（样本太短分位无意义）。

对每个指标独立计算分位，三个条件各自成立与否：

| # | 条件 | 判定公式 |
| --- | --- | --- |
| V1 | PE 历史最便宜 10% 区间 | `current_pe <= percentile(history_pe, 10)` |
| V2 | PB 历史最便宜 10% 区间 | `current_pb <= percentile(history_pb, 10)` |
| V3 | PCF 历史最便宜 10% 区间 | `current_pcf <= percentile(history_pcf, 10)` |

```python
def valuation_group(pe_hist, pb_hist, pcf_hist) -> bool:
    # 前置：每条历史序列 >= 1 年（len >= 250），否则整组 False
    if min(len(pe_hist), len(pb_hist), len(pcf_hist)) < 250:
        return False
    hits = [
        current_pe  <= np.percentile(pe_hist,  10),
        current_pb  <= np.percentile(pb_hist,  10),
        current_pcf <= np.percentile(pcf_hist, 10),
    ]
    return sum(hits) >= 2
```

**口径注意**：

- PE/PB/PCF 为负值或无意义的窗口期（亏损、负净资产、负现金流），
  该数据点应剔除出历史序列；**当前值为负时该条件直接判 False**（负值不代表便宜）。
- PCF 中"市值"与"经营现金流"需同币种同口径（建议 TTM 现金流，见 §8）。
- "最便宜 10% 区间"两种等价实现：`当前值 <= P10(历史)`（阈值法，本文档采用）或
  `percentile_rank(当前值, 历史) <= 0.10`（秩法）；有重复值时两者边界判定略有差异，实现任选其一并保持统一。

## 4. 第二层：短期超跌反弹条件（3 个满足至少 2 个）

### S1 · 52 周回撤 + 反弹确认

两步判定，**先跌到位、再等反弹**：

```python
def s1_drawdown_rebound(prices, is_global) -> bool:
    high_52w = max(prices[-250:])
    low_since_high = min(prices[prices.index(high_52w):])  # 见高点之后的最低价
    threshold = 0.25 if is_global else 0.30

    # 步骤1：回撤幅度达标
    drawdown = (high_52w - low_since_high) / high_52w
    if drawdown < threshold:
        return False

    # 步骤2：已从低点反弹 5%（止跌确认，防接飞刀）
    current = prices[-1]
    return current >= low_since_high * 1.05
```

- 普通股票回撤阈值 **30%**；全球标的 **25%**。
- "从低点反弹 5% 确认"：当前价 ≥ 下跌后低点 × 1.05，即入场必须等反弹出现。
- 数据来源：`high52w` 可直接取雪球行情字段（[stock_monitor.py](../../models/stock_monitor.py) 同 006）；
  "见高点后低点"由 `stock_kline` 日线自算（低点定义两案见 §8-4）。

### S2 · 20 日跑输大盘 15 个百分点

```python
def s2_relative_weakness(stock_prices, index_prices) -> bool:
    stock_ret  = stock_prices[-1] / stock_prices[-20] - 1
    index_ret  = index_prices[-1] / index_prices[-20] - 1
    return (stock_ret - index_ret) <= -0.15   # 跑输 >= 15pp
```

- 窗口：近 **20 个交易日**。
- 跑输 = 个股区间涨跌幅 − 对应大盘指数区间涨跌幅，要求 **≤ −15 个百分点**。

### S3 · 近 5 日极端恐慌下跌

原文口径："跌幅远超平常波动"。**已确认按"5 日累计跌幅"量化**（2026-12-04）：
近 5 日累计跌幅 ≤ −k 倍的日常 5 日滚动波动标准差，k 默认 2.0（可调参数）。

```python
def s3_panic(prices, k=2.0, lookback=60) -> bool:
    # 近5日累计跌幅
    ret_5d = prices[-1] / prices[-6] - 1

    # 平常波动基准：过去 lookback 日的"任意5日滚动收益"标准差
    # （不含当前这5日，避免极端值自我稀释基准）
    rolling_5d = [prices[i] / prices[i - 5] - 1 for i in range(-lookback - 5, -5)]
    sigma_5d = std(rolling_5d)

    return ret_5d <= -k * sigma_5d
```

- k 为调优参数，起值 2.0，回测后可调；建议放入配置常量。

### 组判定

```python
def oversold_group(...) -> bool:
    return sum([s1, s2, s3]) >= 2
```

## 5. 总判定与执行流程

```
对候选池每只股票:
  1. 拉取估值历史(PE/PB/PCF, >=1年) → valuation_group?
  2. 拉取行情(250日K线) + 对应指数K线 → oversold_group?
  3. 两层均 True → 进入选股结果
```

失败短路建议：先算估值层（静态、可缓存每日分位），
不满足直接跳过，再做行情层（需逐日计算，成本更高）。

## 6. 参数汇总表（建议常量配置）

| 参数 | 值 | 所属 | 建议常量名 |
| --- | --- | --- | --- |
| 历史数据最少年限 | 1 年（250 交易日） | 估值组·前置 | `LONG_TERM_MIN_HISTORY_DAYS` |
| 历史便宜分位阈值 | 10%（0.10） | 估值组 V1-V3 | `LONG_TERM_CHEAP_PERCENTILE` |
| 估值组命中数 | ≥ 2 / 3 | 估值组 | `LONG_TERM_MIN_HIT_COUNT` |
| 普通股票回撤阈值 | 30% | 短期组 S1 | `DRAWDOWN_THRESHOLD_NORMAL` |
| 全球标的回撤阈值 | 25% | 短期组 S1 | `DRAWDOWN_THRESHOLD_GLOBAL` |
| 反弹确认幅度 | +5% | 短期组 S1 | `REBOUND_CONFIRM_RATIO` |
| 相对大盘窗口 | 20 个交易日 | 短期组 S2 | `REL_WEAK_WINDOW` |
| 跑输差值 | 15 个百分点（0.15） | 短期组 S2 | `REL_WEAK_GAP` |
| 恐慌观察窗口 | 近 5 日 | 短期组 S3 | `PANIC_WINDOW` |
| 恐慌波动基准窗口 | 60 日 | 短期组 S3 | `PANIC_VOL_LOOKBACK` |
| 恐慌波动倍数 k | 2.0（调优参数） | 短期组 S3 | `PANIC_K` |
| 短期组命中数 | ≥ 2 / 3 | 短期组 | `SHORT_TERM_MIN_HIT_COUNT` |
| 组间关系 | AND（已确认） | 总判定 | 固定逻辑，不做开关 |

## 7. 数据依赖清单（对照项目现状）

| 数据 | 频率 | 用途 | 项目现状 |
| --- | --- | --- | --- |
| 日收盘价 | 日频，≥ 1 年 | 回撤、反弹、收益率、波动基准 | ✅ `stock_kline`（完整 OHLC 日线） |
| 基准指数收盘 | 日频 | S2 | ✅ `stock_bench_kline`（每交易日自动同步） |
| 标的市场类型 | 静态属性 | S1 阈值选择 | ✅ 由 `stock_code` 前缀推导，无需改表 |
| 52 周高低点 | 行情快照 | S1 | ✅ 雪球 `high52w`/`low52w` 字段直取 |
| PE 历史序列 | 日频，≥ 1 年 | V1 | ✅ `stock_valuation_history`：日常监控每日累积 + `backfill_valuation.py` 回补（默认 750 交易日） |
| PB 历史序列 | 日频，≥ 1 年 | V2 | ✅ 同上 |
| 市值、经营现金流 | 季度（财报） | V3（PCF 历史） | ✅ 数据已回补入库（雪球 K 线自带 `pcf`/`market_capital` 列，`stock_valuation_history` 已存）；**判定规则尚未接入 V3**，接入后估值组恢复 3 选 2 |

> 历史回补（2026-12-04）：雪球 K 线端点自带每日 pe/pb/pcf/market_capital 序列，
> `backfill_valuation.py` 按代码去重批量拉取写入，解决估值历史 1 年冷启动问题；
> 写入为幂等 upsert（NULL 不覆盖已有值，日常监控刷新不会抹掉回补数据）。
> 估值历史现约 3 年（750 交易日），远超 250 日分位门槛。
>
> 自动回补（2026-12-10）：新增 active 代码不再需要手动跑脚本。`StockMonitor` 每轮调用
> `_maybe_auto_backfill()`：`stock_valuation_backfill` 按 `stock_code` 去重登记历史不足 250 行的代码，
> 每轮小批量（`VAL_AUTO_BACKFILL_BATCH`，默认 2）拉取 750 交易日并写全部持有该代码的订单行；
> 拉取成功即 `done`（数据源本身历史短也不反复重试），失败按 `VAL_AUTO_BACKFILL_RETRY_HOURS`
> 冷却重试。回补只写 `stock_valuation_history`，策略快照由下一轮 `_check_strategy` 重算。

## 8. 落地口径（2026-12-04 项目勘察确认，原待定项）

| # | 问题 | 结论 |
| --- | --- | --- |
| 1 | "全球标的"如何判定 | 按 `stock_code` 前缀：`SH`/`SZ` 开头 = 普通股票（30% 阈值），其余（`HK…`、美股符号）= 全球标的（25%）。`stock_master` 无市场字段但代码带前缀，无需改表；添加入口不做市场校验（[views/stock_orders.py](../../views/stock_orders.py)），境外代码可进入自选池 |
| 2 | "对应大盘指数"映射 | **复用 006 基准机制**：`resolve_bench_code()`（账户设置 > `IND_BENCH` > 沪深300 `SH000300`），指数日线已在 `stock_bench_kline` 落库。注意：现状是全局单基准而非按股票市场自动映射；白名单（上证/沪深300/创业板指/恒生指数）不含美股指数，如需美股→标普500 要扩充白名单 |
| 3 | PE/PB/PCF 数据源与口径 | PE=`pe_ttm`、PB 取自雪球 `quote_detail`（TTM 口径，[models/stock_monitor.py](../../models/stock_monitor.py)）；`stock_pe`/`stock_pb` 存的是用户阈值**非历史**。V1/V2 需新建日频估值历史快照表（仿 `stock_indicator` 的 `(stock_master_id, trade_date)` 幂等模式）；**V3 无任何现成数据源**（行情未映射市值，经营现金流未接财报接口），实现优先级最低 |
| 4 | S1"低点"定义 | 两案皆可行：a) 直接用雪球 `low52w`（52 周内低点，与 006 先例一致，零成本）；b) 由 `stock_kline` 自算"见高点后低点"（更严格）。实现时任选其一并写死口径，建议 a 起步 |
| 5 | 筛选频率与候选池 | 候选池 = 用户自选监控股（`stock_master` status=active，多用户各自持有，非全市场）；执行方式 = 挂进 `StockMonitor` 轮次，与指标监控同模式——每交易日随行情落一次快照并判定 |

## 9. 与 006 指标监控的复用关系

006（[spec/current/006-stock-indicator.md](./006-stock-indicator.md)）已实现四项指标组合告警，与 010 重叠度高，
判定基础设施可直接复用（`stock_kline` / `stock_bench_kline` / `StockMonitor` 轮次 / 告警冷却）：

| 010 条件 | 006 已实现 | 差异 |
| --- | --- | --- |
| S2 20日跑输 15pp | 20 日跑输基准 15%（`IND_RS20_PCT`） | 参数完全相同，可原样复用 |
| S3 5 日恐慌下跌 | 5 日跌幅 ≥ 2.5×基准跌幅（`IND_RS5_RATIO`，含 ≥3%/≥0.5% 护栏） | 口径不同：006 对基准倍数，010 对自身 5 日波动 σ 倍数（已确认按 5 日累计 + k=2.0） |
| S1 52 周回撤 | 52 周回撤 > 35%（`IND_DRAWDOWN_52W_PCT`） | 006 无 +5% 反弹确认、无普通/全球双阈值 |
| 组合语义 | 四项 AND 才告警 | 010 为每组 3 选 2、两组 AND —— 语义更宽松，单独实现判定函数 |

> 实现建议：010 的 V1-V3 / S1-S3 判定逻辑写成 `utils/` 下纯函数（同 `indicator_rules.py` 风格，可单测），
> 数据快照新建表、执行挂 `StockMonitor` 轮次（同 006 采集模式），告警/邮件/冷却复用现有 `_emit_alarm` 链路。

## 10、小熊策略里面的策略参数弹窗字段解释：

| 弹窗字段              | 作用                                                      |
| --------------------- | --------------------------------------------------------- |
| `cheap_percentile`    | V1/V2/V3 三条估值指标**共用**的"便宜到什么程度算便宜"分位 |
| `drawdown_normal_pct` | S1 A 股回撤阈值                                           |
| `drawdown_global_pct` | S1 全球标的回撤阈值                                       |
| `rebound_confirm_pct` | S1 反弹确认                                               |
| `rel_weak_pct`        | S2 20 日跑输基准                                          |
| `panic_k`             | S3 恐慌波动倍数                                           |
| `panic_window`        | S3 恐慌观察窗口                                           |
| `panic_vol_lookback`  | S3 波动基准窗口                                           |
