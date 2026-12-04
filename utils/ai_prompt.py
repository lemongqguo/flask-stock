"""
AI 分析的输入组装与输出解析（007 AI 个股分析）。

把「系统已有数据」压成一段确定性文本喂给模型，再把模型返回的 JSON 解析成页面可直接渲染的结构。
**不做任何外部取数**：输入只来自 `stock_master` / `stock_warehouse` / `stock_indicator` / `stock_kline`。

输出侧有三道**代码层**的闸门（提示词只能约束方向，兜底必须落在代码里）：
- `data_reliability()`：按「引用范围完整度 × 范围广度 × 数据新鲜度」算一个确定性的可信度；
- `verify_supports()`：校验模型引用的数字是否真出现在给定数据里（防幻觉）；
- `finalize_report()`：数据缺口 / 可信度过低时把方向性评级降级为「持有」并写明原因。

单独成文件的原因：提示词与解析是纯函数，能脱离网络与数据库单测（模型回答不确定，
但"给定回答能解析成什么"必须确定）。
"""
import datetime
import json
import logging
import re

from config import Config
from utils.indicator_rules import n_day_return

logger = logging.getLogger(__name__)

# 提示词版本：改动 SYSTEM_PROMPT 或解析结构时递增，报告里会留痕，便于事后追溯"当时用的哪版"
PROMPT_VERSION = 'ai-007-v3'

DISCLAIMER = '本报告由 AI 基于公开行情数据生成，不构成投资建议。'

# 允许的评级枚举：既是给模型的约束，也是解析时兜底映射的白名单
VERDICTS = ('买入', '增持', '持有', '减持', '回避')

# 模型置信度改为三档（数字自评没有校准意义，页面上会显示成精确概率反而误导）
CONFIDENCE_LEVELS = ('高', '中', '低')

# 三档 → 落库用的代表值（`stock_ai_report.confidence` 是 DECIMAL，历史列表继续可用）
_LEVEL_SCORE = {'高': 85.0, '中': 60.0, '低': 35.0}

_LEVEL_ALIASES = {
    'high': '高', '高': '高',
    'medium': '中', 'mid': '中', 'normal': '中', '中': '中',
    'low': '低', '低': '低',
}

# 数据可信度低于此线：不允许给出方向性评级（只能「持有」）
MIN_RELIABILITY = 45

# 数据新鲜度默认值（可被 Config.AI_DATA_WARN_DAYS / AI_DATA_MAX_AGE_DAYS 覆盖）
DEFAULT_WARN_DAYS = 3
DEFAULT_MAX_AGE_DAYS = 10

# 每个引用范围「应该有哪些字段」：可信度按**已选范围**算，而不是按全量算——
# 用户只勾「行情」时不该因为没勾估值就被判定为数据缺失
_SCOPE_FIELDS = {
    'quote': ('price',),
    'valuation': ('pe', 'pb'),
    'indicator': ('high52w', 'low52w', 'pct_from_low52w', 'drawdown_52w', 'rs_20d'),
    'kline': ('ret_5d', 'ret_20d'),
}

_FIELD_LABELS = {
    'price': '现价',
    'pe': 'PE',
    'pb': 'PB',
    'high52w': '52 周最高',
    'low52w': '52 周最低',
    'pct_from_low52w': '距 52 周低',
    'drawdown_52w': '52 周回撤',
    'rs_20d': '20 日相对基准',
    'ret_5d': '5 日涨跌',
    'ret_20d': '20 日涨跌',
}

# 追问时最多带上的历史轮数（一问一答算一轮）
MAX_FOLLOWUP_TURNS = 3
# 历史回答进提示词前的截断长度：够模型接上文，又不至于让 token 随轮数膨胀
_FOLLOWUP_ANSWER_LIMIT = 800

# 从文本里抽数字（含负号与小数）：用于校验 supports 是否引用了给定数据
_NUMBER_RE = re.compile(r'-?\d+(?:\.\d+)?')


def _cfg_int(name, default):
    """读 `Config` 上的整数配置；缺项或非法值回退默认（纯函数便于单测）。"""
    try:
        return int(getattr(Config, name, default))
    except (TypeError, ValueError):
        return default


def warn_days():
    """超过多少天算「数据偏旧」（提示词明说 + 扣可信度）。"""
    return _cfg_int('AI_DATA_WARN_DAYS', DEFAULT_WARN_DAYS)


def max_age_days():
    """超过多少天直接拒绝分析（避免拿过期数据出结论）。"""
    return _cfg_int('AI_DATA_MAX_AGE_DAYS', DEFAULT_MAX_AGE_DAYS)


_VERDICT_ALIASES = {
    'buy': '买入', 'strong_buy': '买入', '买入': '买入',
    'overweight': '增持', 'add': '增持', '增持': '增持',
    'hold': '持有', 'neutral': '持有', '持有': '持有', '中性': '持有',
    'underweight': '减持', 'reduce': '减持', '减持': '减持',
    'sell': '回避', 'avoid': '回避', '回避': '回避', '卖出': '回避',
}

SYSTEM_PROMPT = """你是一名严谨的 A 股研究助理。用户会给你一只股票的结构化行情与指标数据。

要求：
1. 只依据给定数据推理，缺失的数据要明确说"数据不足"，禁止编造财务数据、行业消息或政策预期，也不要引入任何外部数字；
2. 必须输出**单个 JSON 对象**，不要 Markdown 代码块、不要额外解释文字；
3. JSON 字段固定为：
   - verdict: 五档之一（买入 / 增持 / 持有 / 减持 / 回避）
   - confidence_level: 高 / 中 / 低，表示你对结论的主观把握
   - summary: 一句话核心结论（不超过 80 字）
   - points: 字符串数组，3-5 条关键要点（每条不超过 60 字）
   - supports: 字符串数组，支撑结论的数据依据；**每个数字都必须出现在给定数据里**，没给到的数字不要写
   - risks: 字符串数组，风险与反向可能
   - disclaimer: 固定输出「本报告由 AI 基于公开行情数据生成，不构成投资建议。」
4. 语气客观，不夸大，不使用"必涨""稳赚"等表述；
5. 关键数据缺失、或数据时效明显偏旧时，verdict 给「持有」，并在 points 中写明是哪项数据不足。"""


def _as_date(value):
    """把 trade_date 统一成 `date`；无法识别返回 None。"""
    if value is None or value == '':
        return None
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def data_age_days(trade_date, today=None):
    """
    数据距今天数（自然日）。

    :param trade_date: date / datetime / 'YYYY-MM-DD'
    :param today: 基准日（缺省今天），单测可注入
    :return: int；无法解析返回 None（None ≠ 0，页面显示「—」而不是"很新"）
    """
    day = _as_date(trade_date)
    if day is None:
        return None
    today = today or datetime.date.today()
    return max(0, (today - day).days)


def _num(value, digits=2):
    """把 Decimal/str/None 统一成 float 或 None（不用 0 冒充缺失）。"""
    if value is None or value == '':
        return None
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _pct(value, digits=2):
    """百分比字段：缺失返回 None，保留时返回 float。"""
    return _num(value, digits)


def build_context(stock, warehouse=None, indicator=None, closes=None, scope=None, alarms=None,
                  today=None):
    """
    组装喂给模型的上下文（纯 dict，便于单测）。

    `scope` 是页面「引用数据范围」的落地：不在范围内的字段**一律置 None**，
    这样提示词里显示「数据不足」，模型不会拿用户已关掉的数据下结论。

    :param stock: `stock_master` 行（dict，含 stock_name/stock_code/current_pe/current_pb）
    :param warehouse: `stock_warehouse` 模型对象或 dict（取 current_price 等）
    :param indicator: `stock_indicator` 行（dict），None 表示尚未采集
    :param closes: 个股最近收盘价，升序；用于指标缺失时兜底计算 5 / 20 日涨跌
    :param scope: 引用范围列表（quote / valuation / indicator / kline / alarm），None 表示基础四项全用
    :param alarms: 近期系统告警（dict 或 StockAlarm 对象列表，最多取 5 条）；
                   仅当 scope 含 'alarm' 时进入上下文，否则置空（第四批新增）
    :param today: 计算 `data_age_days` 的基准日（单测注入，缺省今天）
    :return: dict
    """
    def pick(obj, key):
        if obj is None:
            return None
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    scope = tuple(scope) if scope else ('quote', 'valuation', 'indicator', 'kline')
    use_quote = 'quote' in scope
    use_valuation = 'valuation' in scope
    use_indicator = 'indicator' in scope
    use_kline = 'kline' in scope
    use_alarm = 'alarm' in scope

    price = _num(pick(warehouse, 'current_price'))
    if price is None and indicator:
        price = _num(indicator.get('price'))

    ret_5d = _pct(indicator.get('ret_5d')) if (indicator and use_kline) else None
    ret_20d = _pct(indicator.get('ret_20d')) if (indicator and use_kline) else None
    if closes and use_kline:
        if ret_5d is None:
            ret_5d = _pct(n_day_return(closes, 5))
        if ret_20d is None:
            ret_20d = _pct(n_day_return(closes, 20))

    context = {
        'stock_name': pick(stock, 'stock_name'),
        'stock_code': pick(stock, 'stock_code'),
        'price': price if use_quote else None,
        'pe': _num(pick(stock, 'current_pe')) if use_valuation else None,
        'pe_target': _num(pick(stock, 'target_pettm')) if use_valuation else None,
        'pb': _num(pick(stock, 'current_pb')) if use_valuation else None,
        'pb_target': _num(pick(stock, 'target_pb')) if use_valuation else None,
        'high52w': _num(indicator.get('high52w')) if (indicator and use_indicator) else None,
        'low52w': _num(indicator.get('low52w')) if (indicator and use_indicator) else None,
        'pct_from_low52w': _pct(indicator.get('pct_from_low52w')) if (indicator and use_indicator) else None,
        'drawdown_52w': _pct(indicator.get('drawdown_52w')) if (indicator and use_indicator) else None,
        'ret_5d': ret_5d,
        'ret_20d': ret_20d,
        'rs_20d': _pct(indicator.get('rs_20d')) if (indicator and use_indicator) else None,
        'rs_5d_ratio': _num(indicator.get('rs_5d_ratio')) if (indicator and use_indicator) else None,
        'trade_date': str(indicator.get('trade_date')) if indicator and indicator.get('trade_date') else None,
        'has_indicator': indicator is not None and use_indicator,
        'scope': list(scope),
        'data_age_days': None,
    }
    context['data_age_days'] = data_age_days(context.get('trade_date'), today=today)

    # 告警命中的指标：直接告诉模型"系统已判定命中"，避免它把明显风险读成正常
    hits = []
    if indicator and use_indicator:
        for sub, label in (('low52w', '52 周新低'), ('drawdown', '52 周回撤'),
                           ('rs20', '20 日跑输基准'), ('rs5', '5 日急跌')):
            if indicator.get('flag_' + sub):
                hits.append(label)
    context['indicator_hits'] = hits

    # 近期系统告警（第四批）：scope 勾选才注入；未勾选时连键都不放，
    # 提示词里完全不出现告警段，行为与旧版本一致
    if use_alarm:
        alarm_rows = []
        for item in list(alarms or [])[:5]:
            alarm_time = pick(item, 'alarm_time')
            alarm_rows.append({
                'time': (alarm_time.strftime('%Y-%m-%d %H:%M')
                         if hasattr(alarm_time, 'strftime') else str(alarm_time or '')),
                'type': pick(item, 'alarm_type') or 'unknown',
                'text': str(pick(item, 'alarm_text') or '').strip(),
            })
        context['alarms'] = alarm_rows
    return context


def data_reliability(context):
    """
    数据可信度（0-100，确定性计算，不依赖模型自评）。

    三个因子相乘：
    - **完整度**：已选范围内应得的字段有多少真的取到了；
    - **广度**：勾了几个基础范围（只勾「行情」时结论天然更薄，不该拿满分）；
    - **新鲜度**：不知道数据日期打 8 折，偏旧（> AI_DATA_WARN_DAYS）打 7 折。

    :param context: `build_context()` 的返回值
    :return: dict(score, level, age_days, missing, stale)；没有基础范围时 score=None
    """
    scope = list(context.get('scope') or [])
    base = [name for name in ('quote', 'valuation', 'indicator', 'kline') if name in scope]
    age = context.get('data_age_days')

    expected, missing = 0, []
    for name in base:
        for field in _SCOPE_FIELDS[name]:
            expected += 1
            if context.get(field) is None:
                missing.append(field)

    if not expected:
        return {'score': None, 'level': '未知', 'age_days': age, 'missing': [], 'stale': False}

    completeness = (expected - len(missing)) / expected
    breadth = len(base) / 4.0
    score = 100.0 * completeness * (0.5 + 0.5 * breadth)

    stale = age is not None and age > warn_days()
    if age is None:
        score *= 0.8          # 不知道数据是哪天的：不能当成"很新"
    elif stale:
        score *= 0.7

    score = int(round(max(0.0, min(100.0, score))))
    level = '高' if score >= 80 else '中' if score >= 55 else '低'
    return {'score': score, 'level': level, 'age_days': age,
            'missing': missing, 'stale': stale}


def _context_numbers(context):
    """上下文里出现过的所有数字（含绝对值），用于校验模型引用。"""
    values = []
    for key, value in (context or {}).items():
        if key in ('scope', 'stock_code', 'trade_date', 'data_age_days', 'has_indicator'):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        values.append(float(value))
        values.append(abs(float(value)))
    return values


def _number_matches(number, pool):
    """容差匹配：四舍五入 / 绝对值差异在 1% 或 0.02 以内都算命中。"""
    return any(abs(number - candidate) <= max(0.02, abs(candidate) * 0.01)
               for candidate in pool)


def verify_supports(supports, context):
    """
    校验 `supports` 引用的数字是否真在给定数据里（防幻觉的最后一道门）。

    规则：一条依据里**至少有一个数字命中**即视为可核对；完全没有数字的定性表述不判定。
    只有"写了数字但一个都对不上"的条目才会进返回列表。

    :return: list[str]，未能核对的依据原文
    """
    pool = _context_numbers(context)
    if not pool:
        return []
    unverified = []
    for item in supports or []:
        text = str(item)
        numbers = [float(value) for value in _NUMBER_RE.findall(text)]
        if not numbers:
            continue
        if not any(_number_matches(number, pool) for number in numbers):
            unverified.append(text)
    return unverified


def finalize_report(report, context):
    """
    解析后的最后一道代码闸门：算可信度、校验引用、必要时降级评级。

    - 勾了「指标」但快照缺失，或可信度低于 `MIN_RELIABILITY` → 方向性评级降为「持有」；
    - 无论是否降级，都把 `reliability` / `unverified_supports` 写进结果，页面据此提示。

    :param report: `parse_report()` 的返回值
    :param context: `build_context()` 的返回值
    :return: 新的 dict（不修改入参）
    """
    report = dict(report or {})
    reliability = data_reliability(context)
    report['reliability'] = reliability

    reason = ''
    if 'indicator' in (context.get('scope') or []) and not context.get('has_indicator'):
        reason = '缺少指标快照，52 周区间与相对强弱无法判断'
    elif reliability['score'] is not None and reliability['score'] < MIN_RELIABILITY:
        reason = f"引用数据完整度不足（可信度 {reliability['score']}%）"

    capped = bool(reason) and report.get('verdict') in ('买入', '增持', '减持', '回避')
    if capped:
        report['verdict'] = '持有'

    report['degraded'] = bool(reason)
    report['verdict_capped'] = capped
    report['degrade_reason'] = reason
    report['unverified_supports'] = verify_supports(report.get('supports'), context)
    return report


def _fmt(value, suffix='', digits=2):
    """上下文文本里的数字格式化：缺失写「数据不足」，不写 0。"""
    if value is None:
        return '数据不足'
    if isinstance(value, (int, float)):
        return f'{value:.{digits}f}{suffix}'
    return f'{value}{suffix}'


def build_messages(context, dimensions=None):
    """
    组装一次「首次分析」的消息列表。

    :param context: `build_context()` 的返回值
    :param dimensions: 本次要求的分析维度（中文标签列表）；为空表示不限维度
    :return: [{'role': 'system'|'user', 'content': str}]
    """
    lines = [
        f"标的：{context.get('stock_name') or '—'}（{context.get('stock_code') or '—'}）",
        f"现价：{_fmt(context.get('price'))}",
        f"PE（TTM）：{_fmt(context.get('pe'))}｜PE 目标：{_fmt(context.get('pe_target'))}",
        f"PB：{_fmt(context.get('pb'))}｜PB 目标：{_fmt(context.get('pb_target'))}",
        f"52 周区间：{_fmt(context.get('low52w'))} ~ {_fmt(context.get('high52w'))}",
        f"距 52 周低：{_fmt(context.get('pct_from_low52w'), '%')}"
        f"｜52 周回撤：{_fmt(context.get('drawdown_52w'), '%')}",
        f"5 日涨跌：{_fmt(context.get('ret_5d'), '%')}"
        f"｜20 日涨跌：{_fmt(context.get('ret_20d'), '%')}",
        f"20 日相对基准：{_fmt(context.get('rs_20d'), '%')}"
        f"｜5 日跌幅倍数：{_fmt(context.get('rs_5d_ratio'), ' 倍')}",
        f"数据日期：{context.get('trade_date') or '数据不足'}"
        + (f"（距今 {context.get('data_age_days')} 天）" if context.get('data_age_days') is not None else ""),
    ]
    scope = context.get('scope') or []
    # 受限 = 基础四项有缺项；alarm 是附加项，勾上它不算"收了窄"
    if any(key not in scope for key in ('quote', 'valuation', 'indicator', 'kline')):
        lines.append('本次仅允许引用以下数据：' + '、'.join(scope)
                     + '；其余字段显示为「数据不足」，不要据此推断。')
    if not context.get('has_indicator'):
        lines.append('注意：该标的尚未采集指标快照，52 周区间与相对强弱等数据缺失，请据此降低置信度。')

    # 数据新鲜度：把"几天前"直接写进提示词，模型才会在 points 里如实说明时效风险
    age = context.get('data_age_days')
    if age is None:
        lines.append('数据时效：无法确定数据日期，请把时效风险写进 points。')
    elif age > warn_days():
        lines.append(f'数据时效：最新数据已是 {age} 天前，可能已不代表当前市场状态；'
                     '请降低 confidence_level，并在 points 中说明时效风险。')

    # 缺失字段逐项列出：比笼统的"数据不足"更能约束模型不要自行补数
    missing = data_reliability(context)['missing']
    if missing:
        labels = [_FIELD_LABELS.get(field, field) for field in missing]
        lines.append('缺失字段（显示为数据不足，不要推测）：' + '、'.join(labels))

    hits = context.get('indicator_hits') or []
    if hits:
        lines.append('系统已判定的指标命中：' + '、'.join(hits))

    # 近期系统告警（第四批）：scope 勾了「告警」才渲染这一段
    if 'alarm' in scope:
        alarms = context.get('alarms') or []
        if alarms:
            lines.append('近期系统告警（按时间倒序，最多 5 条；监控系统按用户自设阈值自动判定，'
                         '可作为风险佐证，但结论要你自己下）：')
            for item in alarms:
                lines.append(f"- [{item.get('time') or '—'}] {item.get('type') or 'unknown'}："
                             f"{item.get('text') or '—'}")
        else:
            lines.append('近期系统告警：无记录（窗口内没有触发过告警）。')

    dims = [str(dim).strip() for dim in (dimensions or []) if str(dim).strip()]
    if dims:
        lines.append('本次要求的分析维度：' + '、'.join(dims)
                     + '。请在 points 里每个维度至少给一条结论，'
                       '维度对应的数据缺失时直接写「数据不足」，不要从别的维度外推。')

    lines.append('请按要求输出 JSON。')
    return [
        {'role': 'system', 'content': SYSTEM_PROMPT},
        {'role': 'user', 'content': '\n'.join(lines)},
    ]


def build_followup_messages(context, question, previous_report=None, history=None):
    """
    组装「追问」的消息：**真正的多轮对话**。

    数据块与上一轮报告放进 system 只出现一次，历史问答按 user / assistant 原样回放，
    这样第二次追问能记得第一次问过什么，也不会每轮都把整段数据重复一遍推高 token。

    :param question: 用户的追问（已校验非空）
    :param previous_report: 上一次正式分析的结构化 dict（可为 None）
    :param history: 更早的追问轮次，升序 [{'question':.., 'answer':..}]；
                    超过 `MAX_FOLLOWUP_TURNS` 轮只保留最近的
    """
    # 末尾那条才是「标的 + 数据」的用户消息（历史上曾误取 system 全文）
    data_block = [m['content'] for m in build_messages(context)][-1]
    parts = [
        SYSTEM_PROMPT,
        '',
        '【本次对话可用的数据（只能引用这里给出的字段与数字）】',
        data_block,
    ]
    if previous_report:
        parts += [
            '',
            '【上一轮分析结果（JSON）】',
            json.dumps(previous_report or {}, ensure_ascii=False),
        ]
    parts += [
        '',
        '【对话规则】',
        '- 只回答用户本次追问，不要重复整份报告；',
        '- 涉及新数字时只能使用上面的数据，没有就写「数据不足」；',
        '- 结论先行，保持简短。',
    ]

    messages = [{'role': 'system', 'content': '\n'.join(parts)}]
    for turn in list(history or [])[-MAX_FOLLOWUP_TURNS:]:
        asked = str((turn or {}).get('question') or '').strip()
        answered = str((turn or {}).get('answer') or '').strip()
        if not asked or not answered:
            continue
        messages.append({'role': 'user', 'content': asked})
        messages.append({'role': 'assistant', 'content': answered[:_FOLLOWUP_ANSWER_LIMIT]})
    messages.append({'role': 'user', 'content': question})
    return messages


def _strip_code_fence(text):
    """去掉 ```json ... ``` 包裹。"""
    body = (text or '').strip()
    if not body.startswith('```'):
        return body
    body = body.split('\n', 1)[-1]
    if body.rstrip().endswith('```'):
        body = body.rstrip()[:-3]
    return body.strip()


def _normalize_verdict(raw):
    """评级归一化：大小写/英文别名都映射到五档中文，无法识别返回「未知」。"""
    key = str(raw or '').strip().lower()
    return _VERDICT_ALIASES.get(key, '未知')


def _normalize_level(raw):
    """
    置信度归一化：中文三档 / 英文别名 / 旧版 0-100 数字都收敛到「高 / 中 / 低」。

    旧版提示词要求数字，历史报告与旧提示词可能仍返回 0-100，按 75 / 50 切档。
    """
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return '高' if raw >= 75 else '中' if raw >= 50 else '低'
    return _LEVEL_ALIASES.get(str(raw or '').strip().lower(), '未知')


def _as_list(value, limit=8):
    """把模型可能给出的字符串/数组统一成字符串数组，去掉空项。"""
    if value is None:
        return []
    if isinstance(value, str):
        items = [line.strip(' -•\t') for line in value.splitlines()]
    elif isinstance(value, (list, tuple)):
        items = [str(item).strip() for item in value]
    else:
        return []
    return [item for item in items if item][:limit]


def _clip(items, limit):
    """单条长度兜底：超长就截断加省略号（提示词里的字数约束不能只靠模型自觉）。"""
    return [item if len(item) <= limit else item[:limit] + '…' for item in items]


def parse_report(text):
    """
    把模型返回解析成结构化报告。

    **解析失败不抛异常**：退化成「未知评级 + 原文摘要」，页面照样能显示，
    同时在结果里标 `parsed=False`，视图据此提示"模型未按格式返回"。

    :param text: 模型返回的正文
    :return: dict(verdict, confidence, confidence_level, summary, points, supports,
                  risks, disclaimer, raw, parsed)
    """
    raw = (text or '').strip()
    body = _strip_code_fence(raw)

    payload = None
    try:
        payload = json.loads(body)
    except ValueError:
        # 模型偶尔会在 JSON 前后加话术：截取第一个 { 到最后一个 } 再试一次
        start, end = body.find('{'), body.rfind('}')
        if 0 <= start < end:
            try:
                payload = json.loads(body[start:end + 1])
            except ValueError:
                payload = None

    if not isinstance(payload, dict):
        if raw:
            logger.warning('AI 返回不是合法 JSON，退化为纯文本摘要（长度 %s）', len(raw))
        return {
            'verdict': '未知',
            'confidence': None,
            'confidence_level': '未知',
            'summary': raw[:500],
            'points': [],
            'supports': [],
            'risks': [],
            'disclaimer': DISCLAIMER,
            'raw': raw,
            'parsed': False,
        }

    level = _normalize_level(payload.get('confidence_level'))
    confidence = _num(payload.get('confidence'), 0)
    if confidence is not None:
        confidence = max(0.0, min(100.0, confidence))
        if level == '未知':
            level = _normalize_level(confidence)
    elif level != '未知':
        # 只给了档位：落库写一个代表值，历史列表与旧页面仍能显示
        confidence = _LEVEL_SCORE[level]

    return {
        'verdict': _normalize_verdict(payload.get('verdict')),
        'confidence': confidence,
        'confidence_level': level,
        'summary': str(payload.get('summary') or '').strip()[:500],
        # 提示词要求 3-5 条、每条 60 字：解析层只做上限兜底，不替模型补条数
        'points': _clip(_as_list(payload.get('points'), limit=5), 80),
        'supports': _clip(_as_list(payload.get('supports'), limit=6), 120),
        'risks': _clip(_as_list(payload.get('risks'), limit=6), 120),
        # 免责声明以本地常量为准：模型漏写或改写都不能影响合规要求
        'disclaimer': DISCLAIMER,
        'raw': raw,
        'parsed': True,
    }
