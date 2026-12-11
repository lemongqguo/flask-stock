"""
估值+超跌双层选股判定规则（纯函数，无数据库/网络依赖）。

对应 specs：[010 估值+超跌双层选股策略](../spec/current/010-valuation-oversold-strategy.md)。

两层组合关系（2026-12-04 用户确认）：
入选 = 估值组(3选2) AND 超跌组(3选2)。

与 `utils/alarm_rules.py` / `utils/indicator_rules.py` 同风格：规则只有一份实现，
可以被单测完整覆盖（含边界与 NULL 语义）。缺数据一律 False（宁可不报，不可误报）。

- 估值组 V1：PE 处于自身历史最便宜 10% 区间（`current <= P10(history)`，阈值法）
- 估值组 V2：PB 同口径。
- 估值组 V3：PCF（市值/经营现金流）同口径——pcf 历史序列来自雪球 K 线回补，
  数据已入库（stock_valuation_history.pcf），接入后估值组恢复 3 选 2 语义（V1/V2/V3 至少中 2）。
  pcf 历史不足 min_history_days 时 V3 判 False，不拖垮整组（min(pe,pb,pcf) < 250 才整组 False）。
- 超跌组 S1：52 周回撤达阈值（普通 30% / 全球 25%，按 stock_code 前缀判定），
  且已从 52 周低点反弹 5% 确认（低点定义取 010 §8-4 口径 a：雪球 low52w）。
- 超跌组 S2：近 20 个交易日跑输基准 15 个百分点（与 006 的 rs20 判定同式）。
- 超跌组 S3：近 5 日累计跌幅 ≤ -k × σ（σ 为过去 lookback 个 5 日滚动收益的标准差，
  不含当前窗口，避免极端值自我稀释基准；2026-12-04 用户确认按 5 日累计口径）。
"""
import logging
import math
import re as _re

from utils.indicator_rules import n_day_return, pct_change

logger = logging.getLogger(__name__)

# 指标子类型（同时作为 stock_alarm.alarm_subtype 的一段）
SUBTYPE_V1 = 'pe_percentile'
SUBTYPE_V2 = 'pb_percentile'
SUBTYPE_V3 = 'pcf_percentile'
SUBTYPE_S1 = 'drawdown_rebound'
SUBTYPE_S2 = 'rs20'
SUBTYPE_S3 = 'panic5'
VAL_SUBTYPES = (SUBTYPE_V1, SUBTYPE_V2, SUBTYPE_V3)
SHORT_SUBTYPES = (SUBTYPE_S1, SUBTYPE_S2, SUBTYPE_S3)

# 组合信号：估值组与超跌组各自 3 选 2，两组同时通过才入选
SUBTYPE_COMBO = 'combo'

# 参数默认值。与 config.py 的 VAL_* 保持一致，但此处不 import config，
# 以保证本模块是纯函数、可在无配置环境下被单测。
DEFAULT_PARAMS = {
    'min_history_days': 250,        # 估值历史最短交易日数（约 1 年）
    'cheap_percentile': 10.0,       # 历史最便宜百分位区间
    'val_min_hits': 2,              # 估值组命中条数（V1/V2/V3 三条中至少 2 条）
    'drawdown_normal_pct': 30.0,    # 普通股票回撤阈值
    'drawdown_global_pct': 25.0,    # 全球标的回撤阈值
    'rebound_confirm_pct': 5.0,     # 低点反弹确认幅度
    'rel_weak_window': 20,          # 相对基准窗口（交易日）
    'rel_weak_pct': 15.0,            # 跑输基准百分点
    'panic_window': 5,               # 恐慌观察窗口（交易日）
    'panic_vol_lookback': 60,        # 恐慌波动基准窗口（不含当前窗口）
    'panic_k': 2.0,                  # 恐慌波动倍数（调优参数）
    'short_min_hits': 2,            # 超跌组命中条数
}


def _to_float(value):
    """把 Decimal / str / int 安全转成 float；不可用时返回 None。"""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _is_num(value):
    return isinstance(value, (int, float)) and value == value  # 排除 float('nan')


_A_SHARE_CODE = _re.compile(r'^(SH|SZ|BJ)\d+$', _re.IGNORECASE)


def is_global_code(stock_code):
    """
    全球标的判定（010 §8-1）：非 A 股代码即全球标的，用于回撤阈值分档。

    A股 = `SH/SZ/BJ + 数字`（回撤 30%）；其余（港股 5 位数字、美股纯字母等）
    均归全球档（回撤 25%）。

    必须用与市场识别（`market_from_code` / `market_label`）**同一把尺子**：
    只看字母前缀的旧写法会把 `SHOP` / `SHW` 这类以 SH 开头的美股误判成 A 股，
    与 `resolve_bench_for_stock` 给出的标普500 基准自相矛盾，S1 阈值错用 30%。
    """
    if not stock_code:
        return False
    code = str(stock_code).upper().strip()
    return not bool(_A_SHARE_CODE.match(code))


def market_label(stock_code):
    """
    根据股票代码**形态**返回中文市场标签（A股 / 港股 / 美股）。

    识别规则（与 account_settings.resolve_bench_for_stock 同源，避免漂移）：
      SH/SZ 前缀         → A股
      HK 前缀 或 5 位纯数字 → 港股
      纯字母 或 .USOF 开头  → 美股
      空/未知              → 兜底 A股（安全）
    """
    if not stock_code:
        return 'A股'
    code = str(stock_code).upper().strip()
    if _A_SHARE_CODE.match(code):
        return 'A股'
    # 港股：显式 HK 前缀 或 5 位纯数字（你库里主格式）
    if _re.match(r'^HK', code) or _re.match(r'^\d{5}$', code):
        return '港股'
    # 美股：纯字母、带点后缀（BRK.B）、点开头指数（.INX）、. / US / O / F 开头
    if (_re.match(r'^[A-Z]+(\.[A-Z]+)?$', code)
            or _re.match(r'^\.[A-Z]+$', code)
            or _re.match(r'^[\.USOF]', code)):
        return '美股'
    # 兜底 A股——冷门市场也别停摆
    return 'A股'


def percentile_of_history(history, p):
    """
    计算历史序列的第 p 百分位数（线性插值，与 numpy 默认一致）。

    :param history: 数值序列（顺序不限，内部会排序）
    :param p: 百分位 0~100；越界值夹到边界，避免 IndexError / 负索引取反方向
    :return: 空序列或非法输入返回 None
    """
    if history is None:
        return None
    try:
        values = sorted(float(x) for x in history)
    except (TypeError, ValueError):
        return None
    p_value = _to_float(p)
    if not values or not _is_num(p_value):
        return None
    p_value = min(100.0, max(0.0, p_value))

    n = len(values)
    if n == 1:
        return values[0]
    rank = (p_value / 100.0) * (n - 1)
    low = int(math.floor(rank))
    high = min(low + 1, n - 1)
    frac = rank - low
    return values[low] * (1 - frac) + values[high] * frac


def check_cheap(current, history, cheap_percentile):
    """
    当前值是否处于自身历史最便宜 `cheap_percentile`% 区间（010 §3，阈值法）。

    口径：`current <= P(cheap_percentile)(history)`。
    负值/零值不代表便宜——历史序列里的非正值剔除，当前值非正时判 False。
    """
    current_val = _to_float(current)
    if not _is_num(current_val) or current_val <= 0:
        return False

    if history is None:
        return False
    try:
        values = [float(x) for x in history if _to_float(x) is not None and float(x) > 0]
    except (TypeError, ValueError):
        return False
    if not values:
        return False

    threshold = percentile_of_history(values, cheap_percentile)
    if not _is_num(threshold):
        return False
    return current_val <= threshold


def check_drawdown_rebound(price, high52w, low52w, drawdown_pct, rebound_pct):
    """
    S1 · 52 周回撤 + 反弹确认（两步判定，缺一不可）：

    ① 回撤幅度达标：`(high52w - low52w) / high52w >= drawdown_pct%`
       （回撤按低点计，低点取雪球 low52w——52 周内低点，010 §8-4 口径 a）；
    ② 已从低点反弹确认：`price >= low52w × (1 + rebound_pct%)`。
    """
    price_val = _to_float(price)
    high_val = _to_float(high52w)
    low_val = _to_float(low52w)
    dd_pct = _to_float(drawdown_pct)
    rb_pct = _to_float(rebound_pct)
    if not all(_is_num(v) for v in (price_val, high_val, low_val, dd_pct, rb_pct)):
        return False
    if high_val <= 0 or low_val <= 0:
        return False

    # ① 回撤达标（回撤为正的幅度百分比）
    drawdown = (high_val - low_val) / high_val * 100.0
    if drawdown < dd_pct:
        return False
    # ② 反弹确认
    return pct_change(price_val, low_val) >= rb_pct


def _rolling_sigma(series, window, lookback):
    """
    过去 lookback 个「window 日滚动收益」的标准差，**不含当前窗口**。

    当前窗口若计入基准，极端值会自我稀释阈值（跌得越狠 σ 越大 → 阈值越松）。
    :param series: 收盘价序列，**升序**（旧 → 新）
    :return: None 表示数据不足 / 无有效基准 / σ 为 0
    """
    n = len(series)
    if n < 2 * window + lookback + 1:
        return None
    # end 索引落在 [n-window-lookback, n-1-window]，共 lookback 个滚动收益
    # （end <= n-1-window 保证整段在当前窗口开始之前）。
    # 旧区间起点少减了 1，实际取了 lookback+1 个窗口。
    baseline = [
        (series[i] - series[i - window]) / series[i - window] * 100.0
        for i in range(n - window - lookback, n - window)
        if series[i - window] > 0
    ]
    if not baseline:
        return None
    mean = sum(baseline) / len(baseline)
    var = sum((x - mean) ** 2 for x in baseline) / len(baseline)
    sigma = math.sqrt(var)
    return sigma if sigma > 0 else None


def check_panic5(closes, k, window=5, lookback=60):
    """
    S3 · 近 window 日累计恐慌下跌（010 §4，5 日累计口径）：

    `ret_window <= -k × σ`，σ 取 `_rolling_sigma`（不含当前窗口）。

    :param closes: 收盘价序列，**升序**（旧 → 新）
    :param k: 波动倍数（默认 2.0，调优参数）
    :return: 数据不足 / σ 不可用时 False
    """
    k_val = _to_float(k)
    if not _is_num(k_val) or k_val <= 0 or closes is None:
        return False
    try:
        series = [float(x) for x in closes]
    except (TypeError, ValueError):
        return False

    sigma = _rolling_sigma(series, window, lookback)
    if sigma is None:
        return False

    # 当前窗口累计收益（百分比）
    ret_now = pct_change(series[-1], series[-1 - window])
    if ret_now is None:
        return False
    return ret_now <= -k_val * sigma


def _merge_params(params):
    """以默认值为底合并调用方参数（None 值不覆盖），保证返回的参数字段齐备。"""
    merged = dict(DEFAULT_PARAMS)
    if params:
        merged.update({k: v for k, v in params.items() if v is not None})
    return merged


def _check_rs20_weak(ret_20d, bench_ret_20d, rel_weak_pct):
    """S2 · 20 日跑输基准 rel_weak_pct 个百分点（判定式与 006 rs20 一致）。"""
    stock_ret = _to_float(ret_20d)
    bench_ret = _to_float(bench_ret_20d)
    pct = _to_float(rel_weak_pct)
    if not _is_num(stock_ret) or not _is_num(bench_ret) or not _is_num(pct):
        return False
    return (stock_ret - bench_ret) <= -pct


def evaluate_strategy(snapshot, params=None):
    """
    对一个标的的完整双层判定（010 §5）。

    :param snapshot: dict(
        current_pe, pe_history,      # PE 现值 + 自身历史序列（升序，日频）
        current_pb, pb_history,
        current_pcf, pcf_history,   # PCF 现值 + 历史序列（V3，pcf <= 0 的亏损公司不判定）
        price, high52w, low52w,     # 行情快照（S1）
        ret_20d, bench_ret_20d,     # 20 日收益（个股 / 基准，S2，同 006 口径）
        closes,                     # 收盘价序列升序（S3 恐慌判定）
        is_global,                  # 全球标的（S1 用 25% 阈值）
    )
    :param params: 参数 dict，缺省用 DEFAULT_PARAMS
    :return: dict —— metrics（实测值）、flags（V1/V2/S1/S2/S3）、
             val_hits / short_hits（组内命中数）、valuation_pass / oversold_pass、
             combo_hit（两层同时通过）
    """
    snapshot = snapshot or {}
    p = _merge_params(params)

    current_pe = snapshot.get('current_pe')
    pe_history = snapshot.get('pe_history') or []
    current_pb = snapshot.get('current_pb')
    pb_history = snapshot.get('pb_history') or []
    current_pcf = snapshot.get('current_pcf')
    pcf_history = snapshot.get('pcf_history') or []

    pe_hist_days = len(pe_history)
    pb_hist_days = len(pb_history)
    pcf_hist_days = len(pcf_history)
    history_days = min(pe_hist_days, pb_hist_days)

    # 估值组前置：历史不足 1 年整组判 False（样本太短分位无意义，010 §3）
    # pcf 历史不足不拖垮整组（V3 单独判 False），pe/pb 至少都要 ≥ 250 天
    valuation_pass = False
    pe_p10 = percentile_of_history(
        [x for x in (pe_history or []) if _to_float(x) is not None and _to_float(x) > 0],
        p.get('cheap_percentile'),
    )
    pb_p10 = percentile_of_history(
        [x for x in (pb_history or []) if _to_float(x) is not None and _to_float(x) > 0],
        p.get('cheap_percentile'),
    )
    pcf_p10 = percentile_of_history(
        [x for x in (pcf_history or []) if _to_float(x) is not None and _to_float(x) > 0],
        p.get('cheap_percentile'),
    )
    flags = {
        SUBTYPE_V1: False,
        SUBTYPE_V2: False,
        SUBTYPE_V3: False,
    }
    val_hits = 0
    if history_days >= p.get('min_history_days'):
        flags[SUBTYPE_V1] = check_cheap(current_pe, pe_history, p.get('cheap_percentile'))
        flags[SUBTYPE_V2] = check_cheap(current_pb, pb_history, p.get('cheap_percentile'))
        # V3：pcf 历史足够才判定（pcf <= 0 的亏损公司 history 会过滤掉，天然不参与）
        if pcf_hist_days >= p.get('min_history_days'):
            flags[SUBTYPE_V3] = check_cheap(current_pcf, pcf_history, p.get('cheap_percentile'))
        val_hits = sum(1 for sub in VAL_SUBTYPES if flags[sub])
        valuation_pass = val_hits >= p.get('val_min_hits')

    # 超跌组
    is_global = bool(snapshot.get('is_global'))
    drawdown_threshold = (p.get('drawdown_global_pct') if is_global
                           else p.get('drawdown_normal_pct'))
    drawdown = pct_change(snapshot.get('low52w'), snapshot.get('high52w'))  # 负值
    rebound = pct_change(snapshot.get('price'), snapshot.get('low52w'))
    rs_20d = None
    if _is_num(_to_float(snapshot.get('ret_20d'))) and _is_num(_to_float(snapshot.get('bench_ret_20d'))):
        rs_20d = _to_float(snapshot.get('ret_20d')) - _to_float(snapshot.get('bench_ret_20d'))

    closes = snapshot.get('closes') or []
    ret_5d = n_day_return(closes, p.get('panic_window'))
    # 供页面展示的实测 σ（与 check_panic5 内部同口径）
    sigma_5d = None
    try:
        series = [float(x) for x in closes]
        sigma_5d = _rolling_sigma(series, p.get('panic_window'), p.get('panic_vol_lookback'))
    except (TypeError, ValueError):
        sigma_5d = None

    flags[SUBTYPE_S1] = check_drawdown_rebound(
        snapshot.get('price'), snapshot.get('high52w'), snapshot.get('low52w'),
        drawdown_threshold, p.get('rebound_confirm_pct'),
    )
    flags[SUBTYPE_S2] = _check_rs20_weak(
        snapshot.get('ret_20d'), snapshot.get('bench_ret_20d'), p.get('rel_weak_pct'),
    )
    flags[SUBTYPE_S3] = check_panic5(
        closes, p.get('panic_k'), p.get('panic_window'), p.get('panic_vol_lookback'),
    )
    short_hits = sum(1 for sub in SHORT_SUBTYPES if flags[sub])
    oversold_pass = short_hits >= p.get('short_min_hits')

    return {
        'metrics': {
            'current_pe': _to_float(current_pe),
            'current_pb': _to_float(current_pb),
            'current_pcf': _to_float(current_pcf),
            'pe_p10': pe_p10,
            'pb_p10': pb_p10,
            'pcf_p10': pcf_p10,
            'history_days': history_days,
            'pcf_hist_days': pcf_hist_days,
            'is_global': 1 if is_global else 0,
            'price': _to_float(snapshot.get('price')),
            'high52w': _to_float(snapshot.get('high52w')),
            'low52w': _to_float(snapshot.get('low52w')),
            'drawdown_52w': drawdown,
            'rebound_from_low': rebound,
            'ret_5d': ret_5d,
            'sigma_5d': sigma_5d,
            'ret_20d': _to_float(snapshot.get('ret_20d')),
            'bench_ret_20d': _to_float(snapshot.get('bench_ret_20d')),
            'rs_20d': rs_20d,
        },
        'flags': flags,
        'val_hits': val_hits,
        'short_hits': short_hits,
        'valuation_pass': valuation_pass,
        'oversold_pass': oversold_pass,
        'combo_hit': valuation_pass and oversold_pass,
    }


# ----------------------------------------------------------------------
# 告警文案
# ----------------------------------------------------------------------
def _fmt(value, suffix='%'):
    if value is None:
        return '—'
    try:
        return f'{float(value):.2f}{suffix}'
    except (TypeError, ValueError):
        return '—'


def build_strategy_alarm(stock_name, result, params=None, bench_code='', stock_code=''):
    """
    构造策略命中告警文案（一封邮件交代两组六条，收到不用再去页面核对）。

    :param stock_name: 股票名称
    :param result: evaluate_strategy 的返回值
    :param params: 参数 dict，用于文案里回显当前阈值
    :param bench_code: 基准代码（S2 展示用）
    :param stock_code: 股票代码，用于判定所属市场标签（A股 / 港股 / 美股）
    :return: (subject, body)
    """
    p = _merge_params(params)
    m = (result or {}).get('metrics', {})
    flags = (result or {}).get('flags', {})
    bench = bench_code or '基准'
    scope = market_label(stock_code)

    def _hit(flag):
        return '满足' if flag else '不满足'

    subject = f'【{stock_name}】小熊策略命中啦'
    body = (
        f'【{stock_name}】小熊策略双层命中（估值组 {_fmt_pct(p.get("val_min_hits"), " 条")}'
        f'/3、超跌组 {_fmt_pct(p.get("short_min_hits"), " 条")}/3 均达标）：\n'
        f'\n— 估值组（历史 {m.get("history_days")} 个交易日）—\n'
        f'① PE {_fmt(m.get("current_pe"), "")}，历史 P10 为 {_fmt(m.get("pe_p10"), "")}'
        f'（{_hit(flags.get(SUBTYPE_V1))}，阈值 ≤ {_fmt(p.get("cheap_percentile"))} 分位区间）；\n'
        f'② PB {_fmt(m.get("current_pb"), "")}，历史 P10 为 {_fmt(m.get("pb_p10"), "")}'
        f'（{_hit(flags.get(SUBTYPE_V2))}）；\n'
        f'③ PCF {_fmt(m.get("current_pcf"), "")}，历史 P10 为 {_fmt(m.get("pcf_p10"), "")}'
        f'（{_hit(flags.get(SUBTYPE_V3))}）。\n'
        f'\n— 超跌组（{scope}）—\n'
        f'① 52 周回撤 {_fmt(m.get("drawdown_52w"))}、距低点反弹 {_fmt(m.get("rebound_from_low"))}'
        # drawdown_52w 按项目统一口径是负值（006 亦然），阈值也写成「≤ -N%」便于直接比对
        f'（{_hit(flags.get(SUBTYPE_S1))}，回撤阈值 ≤ -{_fmt_pct(p.get("drawdown_global_pct") if m.get("is_global") else p.get("drawdown_normal_pct"))}、'
        f'反弹确认 ≥ {_fmt(p.get("rebound_confirm_pct"))}）；\n'
        f'② 20 日跑输基准（{bench}）：个股 {_fmt(m.get("ret_20d"))} / 基准 {_fmt(m.get("bench_ret_20d"))}'
        f'（{_hit(flags.get(SUBTYPE_S2))}，阈值 ≤ -{_fmt(p.get("rel_weak_pct"))}）；\n'
        f'③ 近 5 日累计 {_fmt(m.get("ret_5d"))}、基准 σ {_fmt(m.get("sigma_5d"), "")}'
        f'（{_hit(flags.get(SUBTYPE_S3))}，阈值 ≤ -{_fmt_pct(p.get("panic_k"), "σ")}）。'
    )
    return subject, body


def _fmt_pct(value, suffix='%'):
    """阈值去掉多余的 0：5.0 → 5；与 indicator_rules 的 _fmt 风格一致。"""
    if value is None:
        return '—'
    try:
        return f"{float(value):g}{suffix}"
    except (TypeError, ValueError):
        return '—'


# ----------------------------------------------------------------------
# 个股级策略参数覆盖（与 indicator_rules.resolve_thresholds 同模式）
# ----------------------------------------------------------------------
# 允许被个股覆盖的字段（与 stock_strategy_config 表字段 1:1 对应）。
# 全局统一的整数门槛（min_history_days / val_min_hits / short_min_hits / rel_weak_window）
# 不在覆盖列表里——策略结构变更成本高，个股改门槛容易出意料外行为。
RESOLVE_FLOAT_FIELDS = (
    'cheap_percentile',
    'drawdown_normal_pct',
    'drawdown_global_pct',
    'rebound_confirm_pct',
    'rel_weak_pct',
    'panic_k',
)
RESOLVE_INT_FIELDS = (
    'panic_window',
    'panic_vol_lookback',
)
RESOLVE_FIELDS = RESOLVE_FLOAT_FIELDS + RESOLVE_INT_FIELDS


def _to_int(val):
    if val is None or val == '':
        return None
    try:
        return int(float(val))  # DECIMAL/str/float 都兜住
    except (TypeError, ValueError):
        return None


def resolve_strategy_params(overrides=None, defaults=None):
    """
    解析最终生效的策略参数：以全局默认值为底，用个股配置行的非空字段逐字段覆盖。

    与 indicator_rules.resolve_thresholds 完全同模式：
    - 表行 dict 字段为 NULL 时跳过 → 继承 defaults
    - defaults 缺省回落到 DEFAULT_PARAMS
    - float 字段转 float，int 字段转 int（DECIMAL 读出来默认是 float，直接当 list 索引会炸）

    :param overrides: stock_strategy_config 的一行（dict）；None 表示无覆盖
    :param defaults: 全局策略参数 dict（监控侧传入）；缺省 DEFAULT_PARAMS
    :return: 完整的 params dict（DEFAULT_PARAMS 全部字段齐备）
    """
    base = dict(_merge_params(defaults))
    if not overrides:
        return base

    for field in RESOLVE_FLOAT_FIELDS:
        raw = overrides.get(field) if isinstance(overrides, dict) else None
        val = _to_float(raw)
        if val is not None:
            base[field] = val

    for field in RESOLVE_INT_FIELDS:
        raw = overrides.get(field) if isinstance(overrides, dict) else None
        val = _to_int(raw)
        if val is not None:
            base[field] = val

    return base
