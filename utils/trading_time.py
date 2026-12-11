"""
多市场交易时段判断。

各市场规则（北京时间，不含法定节假日日历——节假日一律退化为"非交易日"低频轮询，
不丢告警）：

| 市场 | 本地时区 | 上午 | 午休 | 下午 | 对应 A 股周末 |
| --- | --- | --- | --- | --- | --- |
| A 股 (CN) | Asia/Shanghai | 09:30-11:30 | 11:30-13:00 | 13:00-15:00 | 周六日 |
| 港股 (HK) | Asia/Hong_Kong | 09:30-12:00 | 12:00-13:00 | 13:00-16:00 | 周六日 |
| 美股 (US) | America/New_York | ET 9:30-16:00（夏令 BJ 21:30-次日 04:00；冬令 BJ 22:30-次日 05:00） | 无午休 | 同上 | 美东周六日 |

美股按 `zoneinfo` 换算美东日期/时刻，夏令时与跨日归属都自动处理；**判定统一锚定
北京时间入参**（naive 按北京解释，aware 转换到北京），不再依赖服务器本地时区。
"""
import re as _re
from datetime import datetime, time as time_of_day, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    # Python < 3.9 无 zoneinfo（项目已用 3.12，兜底不用）
    ZoneInfo = None


# ---- 公共 ----
TRADING_WEEKDAYS = frozenset({0, 1, 2, 3, 4})   # 周一至周五

BJ_TZ = ZoneInfo('Asia/Shanghai') if ZoneInfo else None
ET_TZ = ZoneInfo('America/New_York') if ZoneInfo else None


def snowball_trade_date(timestamp_ms):
    """
    雪球 K 线的毫秒时间戳 → **北京时间**交易日 `date`。

    雪球日线时间戳通常是交易日北京时间 0 点。旧实现三条路径各说各话：
    pandas 的 `to_datetime(unit='ms')` 按 UTC 解释，`date.fromtimestamp(ts/1000)`
    按服务器本地时区解释——同一条数据在 TZ=Asia/Shanghai 的容器里会差一天，
    导致个股收益窗口与基准窗口错位。统一按 UTC 读入再转北京，和服务器 TZ 无关。
    """
    moment = datetime.fromtimestamp(float(timestamp_ms) / 1000.0, tz=timezone.utc)
    return moment.astimezone(BJ_TZ).date() if BJ_TZ is not None else moment.date()


def _to_bj(moment=None):
    """
    统一把入参归一成**北京时间**的 datetime。

    全模块口径以北京时间定义，旧实现直接用 `datetime.now()`（服务器本地时间），
    容器 TZ=UTC 时 A 股 9:30-15:00 会整体错位 8 小时。显式传参时：
    naive 按北京时间解释（保持既有调用方语义），aware 转换到北京时间。
    """
    if moment is None:
        return datetime.now(BJ_TZ) if BJ_TZ else datetime.now()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=BJ_TZ) if BJ_TZ else moment
    return moment.astimezone(BJ_TZ) if BJ_TZ else moment


# ---- 市场识别 ----
def market_from_code(stock_code):
    """
    根据股票代码形态返回市场标签 ('CN' / 'HK' / 'US' / None)。

    与 account_settings.resolve_bench_for_stock 同源——避免一个改了另一个忘改。
    """
    if not stock_code:
        return None
    code = str(stock_code).strip().upper()
    if _re.match(r'^(SH|SZ|BJ)\d+$', code):
        return 'CN'
    if _re.match(r'^HK', code) or _re.match(r'^\d{5}$', code):
        return 'HK'
    # 纯字母（AAPL）、带点后缀（BRK.B）、点开头的指数（.INX）、雪球 US/O/F 前缀
    if (_re.match(r'^[A-Z]+(\.[A-Z]+)?$', code)
            or _re.match(r'^\.[A-Z]+$', code)
            or _re.match(r'^[\.USOF]', code)):
        return 'US'
    return None


# ---- 交易日 ----
def is_trading_day(moment=None):
    """是否为 A 股交易日（周一至周五）。保留旧签名不动，兼容既有调用方。"""
    return _to_bj(moment).weekday() in TRADING_WEEKDAYS


# ---- 多市场交易日 ----
def is_trading_day_for_market(market, moment=None):
    """
    判断指定市场是否为交易日（周一至周五，不含节假日）。

    :param market: 'CN' / 'HK' / 'US'
    :param moment: 北京时间 datetime

    美股必须按**美东日期**判断：北京时间周六凌晨对应美东周五（仍开市），
    北京时间周一凌晨对应美东周日（休市）。用北京时间星期会两边都判错。
    """
    bj = _to_bj(moment)
    if market == 'US' and ET_TZ is not None:
        return bj.astimezone(ET_TZ).weekday() in TRADING_WEEKDAYS
    return bj.weekday() in TRADING_WEEKDAYS


# ---- 美股：ET → BJ 换算 + DST ----
def _us_bj_session(moment=None):
    """
    计算美股在北京时间的交易窗口。返回 (open, close) 两个 time 对象。

    夏令时（3-11 月）：ET 9:30-16:00 → BJ 21:30-次日 04:00
    冬令时（11-3 月）：ET 9:30-16:00 → BJ 22:30-次日 05:00

    跨日窗口必须用**美东交易日**判星期，不能按北京时间当天（见 _is_us_trading_time）。
    """
    moment = _to_bj(moment)
    if ZoneInfo is None:
        # 兜底：冬令时 21:30-04:00
        return time_of_day(21, 30), time_of_day(4, 0)

    et = moment.astimezone(ET_TZ)
    bj_open_local = datetime.combine(et.date(), time_of_day(9, 30), tzinfo=ZoneInfo('America/New_York'))
    bj_close_local = datetime.combine(et.date(), time_of_day(16, 0), tzinfo=ZoneInfo('America/New_York'))
    bj_open_bj = bj_open_local.astimezone(ZoneInfo('Asia/Shanghai'))
    bj_close_bj = bj_close_local.astimezone(ZoneInfo('Asia/Shanghai'))
    return bj_open_bj.time(), bj_close_bj.time()


# ---- 多市场交易时段 ----
_MARKET_SESSIONS = {
    # market: (morning_open, morning_close, afternoon_open, afternoon_close, has_lunch_break)
    'CN': (time_of_day(9, 30), time_of_day(11, 30),
           time_of_day(13, 0),  time_of_day(15, 0),  True),
    'HK': (time_of_day(9, 30), time_of_day(12, 0),
           time_of_day(13, 0),  time_of_day(16, 0),  True),
    # US 窗口跨日且夏令时变化，不放在这里统一处理——见 _is_us_trading_time
}


def is_trading_time(moment=None):
    """
    当前是否处于 **A 股**常规交易时段。保留旧签名不动，兼容既有调用方。
    """
    moment = _to_bj(moment)
    if not is_trading_day(moment):
        return False
    current = moment.time()
    mo, mc, ao, ac, _ = _MARKET_SESSIONS['CN']
    return (mo <= current <= mc) or (ao <= current <= ac)


def _is_us_trading_time(moment=None):
    """
    美股交易时段：**全部换到美东时区**后再判日期与时刻。

    旧实现用北京时间当天的 weekday + 跨日窗口，导致：
      - 北京时间周六 00:00-05:00（美东周五盘中）被判休市；
      - 北京时间周一 00:00-05:00（美东周日）被误判为交易中。
    改成 ET 9:30-16:00 判定后，跨日与夏令时都由 zoneinfo 自动处理。
    """
    bj = _to_bj(moment)
    if ET_TZ is None:
        # 无 zoneinfo 时的兜底：按北京时间窗口，凌晨归属前一美东交易日
        cur = bj.time()
        open_t, close_t = _us_bj_session(bj)
        if cur >= open_t:
            return bj.weekday() in TRADING_WEEKDAYS
        return ((bj.weekday() - 1) % 7) in TRADING_WEEKDAYS and cur <= close_t
    et = bj.astimezone(ET_TZ)
    if et.weekday() not in TRADING_WEEKDAYS:
        return False
    cur = et.time()
    return time_of_day(9, 30) <= cur <= time_of_day(16, 0)


def is_trading_time_for_market(market, moment=None):
    """
    指定市场当前是否处于交易时段（北京时间）。

    :param market: 'CN' / 'HK' / 'US' / None → None 退化为 A 股
    :param moment: datetime（北京时间）
    """
    market = market or 'CN'
    if market == 'US':
        return _is_us_trading_time(moment)
    if market not in _MARKET_SESSIONS:
        return False
    moment = _to_bj(moment)
    if moment.weekday() not in TRADING_WEEKDAYS:
        return False
    cur = moment.time()
    mo, mc, ao, ac, _ = _MARKET_SESSIONS[market]
    return (mo <= cur <= mc) or (ao <= cur <= ac)


def is_trading_time_for_stock(stock_code, moment=None):
    """
    判断一只股票当前是否处于其所属市场的交易时段。

    :param stock_code: 雪球代码，如 SH600000 / 00700 / HK00700 / AAPL
    :param moment: datetime（北京时间）
    """
    market = market_from_code(stock_code)
    return is_trading_time_for_market(market, moment)


# ---- describe_session 旧接口保留 ----
def describe_session(moment=None):
    """
    返回 A 股当前时段键名（保留旧签名，用于页面展示 / 日志）。

    :return: 'morning' / 'afternoon' / 'noon' / 'closed'
    """
    moment = _to_bj(moment)
    if not is_trading_day(moment):
        return 'closed'
    cur = moment.time()
    mo, mc, ao, ac, _ = _MARKET_SESSIONS['CN']
    if mo <= cur <= mc:
        return 'morning'
    if ao <= cur <= ac:
        return 'afternoon'
    if mc < cur < ao:
        return 'noon'
    return 'closed'


def _market_session_label(market, moment=None):
    """
    某市场当前时段的中文标签。返回形如「早盘交易中」「午间休市」「已收盘」。
    """
    moment = _to_bj(moment)
    if market == 'US':
        if not is_trading_day_for_market(market, moment):
            return '已收盘'
        if _is_us_trading_time(moment):
            return '盘交易中'   # 美股不分早盘午盘（无午休）
        return '已收盘'
    if market not in _MARKET_SESSIONS:
        return ''
    if not is_trading_day_for_market(market, moment):
        return '已收盘'
    cur = moment.time()
    mo, mc, ao, ac, has_lunch = _MARKET_SESSIONS[market]
    if mo <= cur <= mc:
        return '早盘交易中'
    if ao <= cur <= ac:
        return '午盘交易中'
    if has_lunch and mc < cur < ao:
        return '午间休市'
    return '已收盘'


# 市场代码 → 展示名
_MARKET_LABEL = {'CN': 'A股', 'HK': '港股', 'US': '美股'}


def active_markets_summary(moment=None):
    """
    页面侧栏「交易时段」那行的完整文案——列出**所有非已收盘**的市场（含午休）。

    示例输出：
      - 「A股 + 港股 午盘交易中」（A/HK 同活跃，且都在下午盘）
      - 「A股 午间休市，港股 午盘交易中」（A 午休但 HK 还在下午）
      - 「美股 盘交易中」（只有美股凌晨活跃）
      - 「A股 + 港股 午间休市」（午休时段两个市场都在休）
      - 「非交易日」（周六日）
      - 「已收盘」（交易日但全部市场都收了）
    """
    moment = _to_bj(moment)
    # 1. 全市场都不在交易日才显示「非交易日」。
    # 旧实现先看北京时间周末就返回，把周六凌晨仍在交易的美股（美东周五）吞掉了。
    if not any(is_trading_day_for_market(m, moment) for m in ('CN', 'HK', 'US')):
        return '非交易日'

    # 2. 收集各市场的时段标签（午休也算"非已收盘"，要列出来）
    per_market = {}
    for m in ('CN', 'HK', 'US'):
        label = _market_session_label(m, moment)
        per_market[m] = {
            'trading': is_trading_time_for_market(m, moment),
            'label': label,
        }

    # 3. 全部已收盘 → 已收盘
    active_like = [(m, v) for m, v in per_market.items() if v['label'] != '已收盘']
    if not active_like:
        return '已收盘'

    # 4. 有多个市场在活跃 / 午休：如果所有活跃市场的标签**相同**就合并，否则分别写
    all_labels = {v['label'] for _, v in active_like}
    if len(all_labels) == 1:
        markets = '+'.join(_MARKET_LABEL[m] for m, _ in active_like)
        return f'{markets} {active_like[0][1]["label"]}'

    parts = []
    for m, info in active_like:
        parts.append(f'{_MARKET_LABEL[m]} {info["label"]}')
    return '，'.join(parts)
