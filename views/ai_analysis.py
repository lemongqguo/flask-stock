"""
AI 个股分析视图（007 AI 个股分析）。

路由（蓝图 `ai`，挂载前缀 `/stock/ai`）：

- `GET  /stock/ai/`           报告工作台：顶部搜索定标的 + 标的条 / 报告 / 参数 + 快照 + 历史
- `GET  /stock/ai/api/search` 标的搜索（名称 / 代码，服务端真查库），供顶部搜索框下拉
- `POST /stock/ai/analyze`    生成一次分析（写库留痕）
- `POST /stock/ai/ask`        基于最近一次分析追问（也留痕，verdict=问答）
- `POST /stock/ai/config`     保存非凭据参数（温度 / 上限 / 引用范围 / 开关）
- `POST /stock/ai/test`       连通测试（真实请求，会消耗少量 Token）

视图保持薄：校验 → 模型/客户端 → 渲染或重定向；提示词组装与解析在 `utils/ai_prompt.py`。
"""
import datetime
import logging

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for

from models.stock_ai import (
    DATA_SCOPES,
    DIMENSIONS,
    DIMENSION_DESCS,
    VERDICT_QA,
    StockAiConfig,
    StockAiReport,
    parse_dimensions,
)
from models.stock_alarm import StockAlarm
from models.stock_indicator import StockIndicator
from models.stock_kline import StockKline
from models.stock_master import StockMaster
from models.stock_warehouse import StockWarehouse
from utils import ai_client
from utils.ai_prompt import (
    MAX_FOLLOWUP_TURNS,
    PROMPT_VERSION,
    build_context,
    build_followup_messages,
    build_messages,
    finalize_report,
    max_age_days,
    parse_report,
    warn_days,
)
from utils.access import can_manage, owner_scope
from utils.decorators import login_required

logger = logging.getLogger(__name__)

ai_bp = Blueprint('ai', __name__)

# 追问长度上限：既防误贴超长文本刷 Token，也避免把表单塞爆
QUESTION_MAX_LENGTH = 300
# 报告页保留的历史条数
HISTORY_LIMIT = 8
# 顶部搜索下拉一次最多给几条（服务端真查库，不是前端过滤已渲染行）
SEARCH_LIMIT = 12
# 搜索关键字长度上限：再长也匹配不到有意义的标的，截断防刷
SEARCH_MAX_LENGTH = 32
# 「最近分析」快捷入口条数（跨标的，只在未选标的时展示）
RECENT_LIMIT = 5

# 能力卡片图标：与 DIMENSIONS 一一对应，图标走 theme.js 注入的内联 sprite
DIM_ICONS = {
    'valuation': 'i-scale',
    'technical': 'i-candles',
    'relative': 'i-compare',
    'position': 'i-target',
    'quantitative': 'i-chart',
    'risk': 'i-shield',
}


def _month_start(today=None):
    """本月第一天（含 00:00:00），用于月度调用计数。"""
    today = today or datetime.date.today()
    return datetime.datetime.combine(today.replace(day=1), datetime.time.min)


def _usage(limit):
    """
    本月调用情况。

    :return: dict(used, limit, remaining, unlimited)；计数查询失败时 used=None（不误拦）
    """
    used = StockAiReport.count_since(_month_start())
    if used is None:
        return {'used': None, 'limit': limit, 'remaining': None, 'unlimited': limit <= 0}
    return {
        'used': used,
        'limit': limit,
        'remaining': max(0, limit - used) if limit > 0 else None,
        'unlimited': limit <= 0,
    }


def _limit_reached(usage):
    """是否已达月度上限（limit<=0 视为不限）。"""
    if usage['unlimited'] or usage['used'] is None:
        return False
    return usage['used'] >= usage['limit']


def _load_context(stock_id, scope=None):
    """
    取该标的的输入数据（全部来自已有表，不抓外部数据）。

    :param scope: 「引用数据范围」白名单，不在范围内的字段由 `build_context` 置空
    :return: (stock, context)；stock 不存在时返回 (None, None)
    """
    stock = StockMaster.get_by_id(stock_id)
    # 越权防护（2026-10-26）：AI 分析消耗的是大家共享的月度额度与 Token，
    # 别人的标的直接按不存在处理——既不分析，也不写进自己的历史
    if not stock or not can_manage(stock):
        return None, None

    warehouse = StockWarehouse.get_by_stock_master_id(stock_id)
    indicator = StockIndicator.get_latest(stock_id)
    closes = StockKline.get_recent_closes(stock_id, limit=25)
    # 告警上下文（第四批）：scope 勾了「告警」才查——没勾不花这次查询，
    # 查询失败按空列表处理（提示词会说明"无记录"，不阻断分析）
    alarms = None
    if scope and 'alarm' in scope:
        try:
            alarms = StockAlarm.get_by_stock_master_id(stock_id, limit=5)
        except Exception:
            logger.exception('加载近期告警失败 stock_id=%s', stock_id)
            alarms = []
    return stock, build_context(stock, warehouse, indicator, closes, scope=scope, alarms=alarms)


def _stale_message(context):
    """
    数据过期拦截：超过 `AI_DATA_MAX_AGE_DAYS` 直接拒绝分析。

    过期数据上做技术面 / 位置判断没有意义，宁可让用户先跑采集；
    未过期但偏旧的只在提示词里说明并扣可信度（`data_reliability`）。

    :return: 拒绝原因；可以分析返回空串
    """
    age = (context or {}).get('data_age_days')
    limit = max_age_days()
    if age is None or age <= limit:
        return ''
    return (f'行情数据已是 {age} 天前（上限 {limit} 天），'
            '为避免用过期数据出结论，请先运行指标采集后再试。')


def _followup_history(stock_id, previous):
    """
    取多轮追问的历史：只拿**上一轮正式分析之后**的问答，升序。

    `previous` 没有 `created_at`（测试桩 / 异常数据）时返回空列表——不猜顺序，
    等价于退化成单轮追问，而不是把不相干的旧问答混进来。
    """
    since = (previous or {}).get('created_at')
    if not since:
        return []
    history = []
    for row in StockAiReport.list_followups_after(stock_id, since, limit=MAX_FOLLOWUP_TURNS):
        content = row.get('content') or {}
        question, answer = content.get('question'), content.get('answer')
        if question and answer:
            history.append({'question': question, 'answer': answer})
    return history


def _qa_thread(stock_id, latest_id):
    """
    报告页的「上文对话」：当前这条问答之前的最近几轮，按时间升序。

    只用于展示；真正发给模型的顺序由 `_followup_history` 决定。
    """
    turns = []
    for row in StockAiReport.list_followups(stock_id, limit=MAX_FOLLOWUP_TURNS + 1):
        if row.get('id') == latest_id:
            continue
        content = row.get('content') or {}
        if content.get('question') and content.get('answer'):
            turns.append({'question': content['question'], 'answer': content['answer']})
        if len(turns) >= MAX_FOLLOWUP_TURNS:
            break
    return list(reversed(turns))


def _page_url(stock_id=None):
    """回跳本页：有标的就带上，避免保存参数后丢失上下文。"""
    if stock_id:
        return url_for('ai.page', stock_id=stock_id)
    return url_for('ai.page')


def _wants_json():
    """前端 fetch 异步提交（theme.js initAiAnalyze 带 `X-Requested-With: fetch`）时
    返回 JSON；普通表单 POST（无 JS 时的渐进增强路径）仍走 flash + 回跳，行为不变。"""
    return request.headers.get('X-Requested-With') == 'fetch'


def _fail(message, redirect_url, status=400):
    """失败响应分流：fetch 走 JSON（页面行内展示错误，不丢未保存的参数）；
    普通 POST 保持既有的 flash + 回跳。"""
    if _wants_json():
        return jsonify({'ok': False, 'error': message}), status
    flash(message, 'error')
    return redirect(redirect_url)


def _snapshot_map(stocks):
    """{stock_id: 最新指标快照}：一次 IN 查询喂搜索下拉的价格位，避免逐标 N+1。"""
    ids = [stock['id'] for stock in stocks]
    if not ids:
        return {}
    try:
        return StockIndicator.get_latest_batch(ids) or {}
    except Exception:
        logger.exception('加载指标快照失败，价格位按「—」渲染')
        return {}


def _price_map(stock_ids):
    """
    {stock_id: 现价}：一次批量取，避免搜索下拉逐标查询。

    现价以 `stock_warehouse.current_price` 为准（与订单列表 / 编辑页一致），
    该列缺失时回退指标快照里的 `price`；两个都没有才是真的没有（页面渲染「—」）。
    """
    if not stock_ids:
        return {}
    prices = {}
    try:
        quotes = StockMaster.get_quotes_by_ids(stock_ids, owner_user_id=owner_scope())
        for row in quotes or []:
            if row.get('current_price') is not None:
                prices[row['id']] = float(row['current_price'])
    except Exception:
        logger.exception('批量取现价失败')
    return prices


def _search_items(rows, snapshots, prices):
    """把标的行序列化成搜索下拉要的字段（价格缺失给 None，由前端渲染「—」）。"""
    items = []
    for row in rows:
        sid = row.get('id')
        price = prices.get(sid)
        if price is None:
            price = (snapshots.get(sid) or {}).get('price')
        items.append({
            'id': sid,
            'name': row.get('stock_name') or '',
            'code': row.get('stock_code') or '',
            'price': float(price) if price is not None else None,
            # 跳转地址由服务端生成，前端不自己拼 URL
            'url': url_for('ai.page', stock_id=sid),
        })
    return items


def _current_price(stock_id, snapshot):
    """
    该标的的现价：warehouse 优先，指标快照兜底，都没有返回 None（页面渲染「—」）。
    """
    try:
        warehouse = StockWarehouse.get_by_stock_master_id(stock_id)
    except Exception:
        logger.exception('读取现价失败 stock_id=%s', stock_id)
        warehouse = None
    value = getattr(warehouse, 'current_price', None)
    if value is None:
        value = (snapshot or {}).get('price')
    return float(value) if value is not None else None


def _stock_total():
    """标的总数，用于区分「还没有任何标的」；查询失败返回 None（不误报空）。"""
    try:
        _, total = StockMaster.get_all(page=1, per_page=1, owner_user_id=owner_scope())
    except Exception:
        logger.exception('统计标的数量失败')
        return None
    return int(total or 0)


def _kline_signal(stock_id):
    """K 线信号：返回 (文案, 语义色)。取不到按「震荡」处理，不编造。"""
    try:
        signal = StockKline.get_latest_signal(stock_id)
    except Exception:
        logger.exception('读取 K 线信号失败 stock_id=%s', stock_id)
        return '震荡', 'flat'
    return {'golden_cross': ('金叉', 'up'), 'death_cross': ('死叉', 'down')}.get(
        signal, ('震荡', 'flat'))


def _effective_model(config):
    """
    实际会发出去的模型：参数面板里保存的那个，不在候选清单内就回退到默认模型。

    回退是必要的——`AI_MODEL` 曾经允许填「a,b,c」整串并存进库里，
    把这种串发给网关必然失败（见 changes/2026-10-22-ai-model-list.md）。

    :return: (model, stale)；stale=True 表示保存的值已失效、被回退了
    """
    fallback = ai_client.default_model()
    saved = (config.get('model') or '').strip()
    if saved and ai_client.is_allowed_model(saved):
        return saved, False
    return fallback, bool(saved) and saved != fallback


def _selection(config):
    """
    解析本次调用用哪个模型、哪些维度：表单优先，缺省回退参数面板里保存的默认值。

    :return: (model, dimension_keys, error)；error 非空表示不能发起调用
    """
    default_model, _ = _effective_model(config)
    model = (request.form.get('model') or '').strip() or default_model
    # 表单里塞了清单外的模型（伪造参数 / 页面过期）→ 拒绝。
    # 注意：**只有库里保存的旧值才回退**（见 _effective_model），表单提交要显式报错，
    # 否则用户改了环境变量却不知道自己提交的是什么模型。
    if not ai_client.is_allowed_model(model):
        return None, None, '模型不可用：请检查环境变量 AI_MODEL / AI_MODELS'

    default_dims = config.get('dimension_keys') or list(DIMENSIONS)
    raw = request.form.getlist('dimensions')
    dim_keys = parse_dimensions(raw, default=default_dims) if raw else default_dims
    return model, dim_keys, ''


@ai_bp.route('/')
@login_required
def page():
    """
    AI 分析工作台：顶部搜索定标的 → 标的条 / 报告 / 参数 + 快照 + 历史。

    页面**不加载全量标的列表**：标的由 `?stock_id=`（订单列表行内「AI 分析」按钮直达）
    或顶部搜索框（走 `/stock/ai/api/search`）确定。
    """
    config = StockAiConfig.effective()
    ai_info = ai_client.describe_settings()
    usage = _usage(config['monthly_limit'])

    # ?stock_id= 是唯一入口；取不到就进"未选标的"空态，不再默认选中第一只
    raw_stock_id = request.args.get('stock_id', type=int)
    stock = None
    if raw_stock_id:
        try:
            stock = StockMaster.get_by_id(raw_stock_id)
        except Exception:
            logger.exception('加载 AI 页标的失败 stock_id=%s', raw_stock_id)
            flash('加载标的失败，请稍后重试。', 'error')
            stock = None
    if stock and not can_manage(stock):
        # 别人的标的：按"未选标的"空态渲染，不报错也不泄露其存在性
        stock = None
    stock_id = stock['id'] if stock else None

    reports = []
    latest = None
    snapshot = None
    price = None
    thread = []
    signal_text, signal_tone = '—', 'flat'
    if stock_id:
        reports = StockAiReport.list_by_stock(stock_id, limit=HISTORY_LIMIT)
        latest = reports[0] if reports else None
        try:
            snapshot = StockIndicator.get_latest(stock_id)
        except Exception:
            logger.exception('加载指标快照失败 stock_id=%s', stock_id)
            snapshot = None
        signal_text, signal_tone = _kline_signal(stock_id)
        price = _current_price(stock_id, snapshot)
        # 刚从分析/追问跳回来时定位到那一条（校验归属，避免串标的）
        report_id = request.args.get('report_id', type=int)
        if report_id and latest and report_id != latest.get('id'):
            picked = StockAiReport.get_by_id(report_id)
            if picked and picked.get('stock_master_id') == stock_id:
                latest = picked
        # 当前这条是追问时，把上文对话一并渲染（模型侧同属真正的多轮）
        if latest and latest.get('verdict') == VERDICT_QA:
            thread = _qa_thread(stock_id, latest.get('id'))

    # 未启用 / 未配置的原因由客户端给出：页面只展示，不自己拼一套判断
    ready, ready_reason = ai_client.is_ready()
    if ready and not config['enabled']:
        ready, ready_reason = False, 'AI 分析已在参数里关闭（stock_ai_config.enabled=0）'

    dim_cards = [{'key': key, 'label': DIMENSIONS[key],
                  'desc': DIMENSION_DESCS.get(key, ''),
                  'icon': DIM_ICONS.get(key, 'i-sparkles')}
                 for key in DIMENSIONS]

    # 页面显示"实际会发出去的那个模型"：库里没存 → 默认；存了但已不在候选清单 → 已回退
    model, model_stale = _effective_model(config)
    if model_stale:
        model_badge = '已回退'
    elif model and model == ai_client.default_model():
        model_badge = '默认'
    else:
        model_badge = ''

    return render_template(
        'ai_analysis.html',
        stock=stock,
        stock_id=stock_id,
        stock_total=_stock_total(),
        reports=reports,
        thread=thread,
        data_warn_days=warn_days(),
        recent=[] if stock_id else StockAiReport.list_recent(limit=RECENT_LIMIT),
        latest=latest,
        snapshot=snapshot,
        price=price,
        signal_text=signal_text,
        signal_tone=signal_tone,
        config=config,
        ai_info=ai_info,
        model=model,
        model_badge=model_badge,
        model_stale=model_stale,
        models=ai_client.available_models(),
        dims=DIMENSIONS,
        dim_cards=dim_cards,
        usage=usage,
        ready=ready,
        ready_reason=ready_reason,
        scopes=DATA_SCOPES,
        prompt_version=PROMPT_VERSION,
        qa_verdict=VERDICT_QA,
        question_max=QUESTION_MAX_LENGTH,
        search_min=1,
    )


@ai_bp.route('/api/search')
@login_required
def search():
    """
    标的搜索（顶部搜索框下拉用）：按名称或代码**服务端真查库**。

    `q` 为空直接返回空列表——绝不退化成"返回全部"，否则又变回铺全量名单。
    """
    keyword = (request.args.get('q') or '').strip()
    if not keyword:
        return jsonify({'items': [], 'total': 0, 'truncated': False})
    keyword = keyword[:SEARCH_MAX_LENGTH]

    try:
        rows, total = StockMaster.get_all(page=1, per_page=SEARCH_LIMIT,
                                          search_query=keyword,
                                          owner_user_id=owner_scope())
    except Exception:
        logger.exception('搜索标的失败 keyword=%s', keyword)
        return jsonify({'items': [], 'total': 0, 'truncated': False,
                        'error': '搜索失败，请稍后重试'}), 500

    rows = rows or []
    total = int(total or 0)
    return jsonify({
        'items': _search_items(rows, _snapshot_map(rows), _price_map([r['id'] for r in rows])),
        'total': total,
        'truncated': total > len(rows),
    })


@ai_bp.route('/analyze', methods=['POST'])
@login_required
def analyze():
    """生成一次分析并落库。失败一律回页面提示，不向浏览器抛异常。

    fetch 异步提交（`X-Requested-With: fetch`）时返回 JSON：点「生成分析」后页面停在
    原地显示「分析中」浮层，成功回跳报告、失败行内提示——整页 POST 要干等 AI 响应
    （推理型模型可达数分钟），失败回跳还会丢掉用户刚改的参数。
    """
    stock_id = request.form.get('stock_id', type=int)
    if not stock_id:
        return _fail('请先选择标的', url_for('ai.page'))

    config = StockAiConfig.effective()
    ready, reason = ai_client.is_ready()
    if not ready:
        return _fail(reason, url_for('ai.page', stock_id=stock_id))
    if not config['enabled']:
        return _fail('AI 分析已在参数里关闭，请先在下方开启。', url_for('ai.page', stock_id=stock_id))

    usage = _usage(config['monthly_limit'])
    if _limit_reached(usage):
        return _fail(f"本月调用已达上限（{usage['limit']} 次），请调整月度上限或下月再试。",
                     url_for('ai.page', stock_id=stock_id))

    model, dim_keys, selection_error = _selection(config)
    if selection_error:
        return _fail(selection_error, url_for('ai.page', stock_id=stock_id))
    dim_labels = [DIMENSIONS[key] for key in dim_keys]

    stock, context = _load_context(stock_id, config['scope'])
    if not stock:
        return _fail('标的不存在或已被删除', url_for('ai.page'))

    stale = _stale_message(context)
    if stale:
        return _fail(stale, url_for('ai.page', stock_id=stock_id))

    result = ai_client.call_ai(
        build_messages(context, dim_labels),
        temperature=config['temperature'],
        max_tokens=config['max_tokens'],
        model=model,
    )
    if not result['ok']:
        # 上游（模型网关）失败：JSON 路径用 502，与参数类错误区分
        return _fail(f"分析失败：{result['error']}", url_for('ai.page', stock_id=stock_id), status=502)

    # 代码层最后一道闸门：可信度、引用校验、数据缺口降级
    report = finalize_report(parse_report(result['text']), context)
    content = {
        'summary': report['summary'],
        'points': report['points'],
        'supports': report['supports'],
        'risks': report['risks'],
        'disclaimer': report['disclaimer'],
        'raw': report['raw'],
        'parsed': report['parsed'],
        'confidence_level': report.get('confidence_level'),
        'reliability': report.get('reliability'),
        'degraded': report.get('degraded'),
        'verdict_capped': report.get('verdict_capped'),
        'degrade_reason': report.get('degrade_reason'),
        'unverified_supports': report.get('unverified_supports'),
        'context': context,
        'scope': config['scope'],
        'dimensions': dim_labels,
        'dimension_keys': dim_keys,
    }
    new_id = StockAiReport.create(
        stock_master_id=stock_id,
        model=result['model'],
        prompt_version=PROMPT_VERSION,
        verdict=report['verdict'],
        confidence=report['confidence'],
        content=content,
        tokens_used=result['tokens'],
    )
    if new_id is None:
        flash('分析已完成但保存失败，请稍后重试。', 'error')
    elif not report['parsed']:
        flash('分析已保存，但模型未按约定格式返回，已按纯文本摘要展示。', 'warning')
    else:
        level = report.get('confidence_level') or '—'
        reliability = report.get('reliability') or {}
        score = reliability.get('score')
        score_text = f'{score}%' if score is not None else '—'
        note = f"，因数据缺口评级降为「{report['verdict']}」" if report.get('verdict_capped') else ''
        flash(f"分析完成：{report['verdict']}（模型自评 {level}"
              f"，数据可信度 {score_text}{note}），"
              f"模型 {result['model']}，消耗 {result['tokens']} tokens。",
              'warning' if report.get('verdict_capped') else 'success')
    target = url_for('ai.page', stock_id=stock_id, report_id=new_id or '')
    if _wants_json():
        # flash 已入会话：前端 window.location 落到目标页时原样展示
        return jsonify({
            'ok': True,
            'redirect': target,
            'verdict': report['verdict'],
            'tokens': result['tokens'],
            'parsed': report['parsed'],
        })
    return redirect(target)


@ai_bp.route('/ask', methods=['POST'])
@login_required
def ask():
    """基于最近一次正式分析追问；问答同样留痕，便于复盘。

    与 analyze 同构的渐进增强：fetch 异步提交（`X-Requested-With: fetch`）走 JSON
    （成功返回 redirect，前端整页落定；失败行内提示，输入内容不丢）；
    普通表单 POST（无 JS）保持 flash + 回跳。"""
    stock_id = request.form.get('stock_id', type=int)
    question = (request.form.get('question') or '').strip()
    page_url = url_for('ai.page', stock_id=stock_id) if stock_id else url_for('ai.page')
    if not stock_id:
        return _fail('请先选择标的', url_for('ai.page'))
    if not question:
        return _fail('追问内容不能为空', page_url)
    if len(question) > QUESTION_MAX_LENGTH:
        return _fail(f'追问内容过长（上限 {QUESTION_MAX_LENGTH} 字）', page_url)

    config = StockAiConfig.effective()
    ready, reason = ai_client.is_ready()
    if not ready:
        return _fail(reason, page_url)
    if not config['enabled']:
        return _fail('AI 分析已在参数里关闭，请先在下方开启。', page_url)

    previous = StockAiReport.latest_analysis(stock_id)
    if not previous:
        return _fail('请先生成一次分析，再进行追问', page_url)

    usage = _usage(config['monthly_limit'])
    if _limit_reached(usage):
        return _fail(f"本月调用已达上限（{usage['limit']} 次），请调整月度上限或下月再试。", page_url)

    model, _, selection_error = _selection(config)
    if selection_error:
        return _fail(selection_error, page_url)

    stock, context = _load_context(stock_id, config['scope'])
    if not stock:
        return _fail('标的不存在或已被删除', url_for('ai.page'))

    stale = _stale_message(context)
    if stale:
        return _fail(stale, page_url)

    # 多轮：把上一轮分析之后的问答按顺序回放给模型（最多 MAX_FOLLOWUP_TURNS 轮）
    history = _followup_history(stock_id, previous)
    result = ai_client.call_ai(
        build_followup_messages(context, question, previous.get('content'), history),
        temperature=config['temperature'],
        max_tokens=config['max_tokens'],
        model=model,
    )
    if not result['ok']:
        return _fail(f"追问失败：{result['error']}", page_url, status=502)

    new_id = StockAiReport.create(
        stock_master_id=stock_id,
        model=result['model'],
        prompt_version=PROMPT_VERSION,
        verdict=VERDICT_QA,
        confidence=None,
        content={'question': question, 'answer': result['text'],
                 'parsed': True, 'history_turns': len(history)},
        tokens_used=result['tokens'],
    )
    if new_id is None:
        return _fail('追问已得到回答，但保存失败，请重试。', page_url)
    turns = f"（已带入 {len(history)} 轮上文）" if history else ''
    flash(f"追问完成{turns}，消耗 {result['tokens']} tokens。", 'success')
    redirect_url = url_for('ai.page', stock_id=stock_id, report_id=new_id)
    if _wants_json():
        # flash 照常入会话：整页落定后顶部显示成功条
        return jsonify({'ok': True, 'redirect': redirect_url})
    return redirect(redirect_url)


def _parse_config_form():
    """
    解析参数表单。

    :return: (payload, errors)；非法值不落库
    """
    payload, errors = {}, []

    payload['enabled'] = 1 if request.form.get('enabled') else 0

    raw_temp = (request.form.get('temperature') or '').strip()
    if raw_temp == '':
        payload['temperature'] = None
    else:
        try:
            temperature = float(raw_temp)
        except ValueError:
            errors.append('温度必须是数字')
        else:
            if not 0 <= temperature <= 2:
                errors.append('温度需在 0 ~ 2 之间')
            else:
                payload['temperature'] = temperature

    for field, label, low, high in (
        ('max_tokens', '单次最大 Token', 100, 32000),
        ('monthly_limit', '月度调用上限', 0, 100000),
    ):
        raw = (request.form.get(field) or '').strip()
        if raw == '':
            payload[field] = None
            continue
        try:
            value = int(raw)
        except ValueError:
            errors.append(f'{label}必须是整数')
            continue
        if value < low or value > high:
            errors.append(f'{label}需在 {low} ~ {high} 之间')
            continue
        payload[field] = value

    scopes = [key for key in request.form.getlist('data_scope') if key in DATA_SCOPES]
    if not scopes:
        errors.append('至少选择一项引用数据范围')
    else:
        payload['data_scope'] = ','.join(scopes)

    # 模型：只能从候选清单里选（清单来自 AI_MODELS + AI_MODEL），留空表示跟随环境变量
    model = (request.form.get('model') or '').strip()
    if model and not ai_client.is_allowed_model(model):
        errors.append('所选模型不在可选清单内')
    else:
        payload['model'] = model or None

    dim_keys = [key for key in request.form.getlist('dimensions') if key in DIMENSIONS]
    if not dim_keys:
        errors.append('至少选择一个分析维度')
    else:
        payload['dimensions'] = ','.join(dim_keys)

    return payload, errors


@ai_bp.route('/config', methods=['POST'])
@login_required
def save_config():
    """保存非凭据参数。密钥不在此处、也不在数据库里。"""
    payload, errors = _parse_config_form()
    if errors:
        flash('参数未保存：' + '；'.join(errors), 'error')
    elif StockAiConfig.upsert(**payload):
        flash('AI 参数已保存', 'success')
    else:
        flash('AI 参数保存失败，请稍后重试。', 'error')
    return redirect(_page_url(request.form.get('stock_id', type=int)))


@ai_bp.route('/test', methods=['POST'])
@login_required
def test():
    """
    连通测试（Composer 里与「密钥」同一处）：发一次真实请求，页面已提示会消耗少量 Token。

    三个可选参数：
    - `api_key`：本次录入的密钥，写入**进程内存**后立即用于测试（不落库、不回显、不写日志）；
    - `model`：测试哪个模型（Composer 下拉选的那个），必须在候选清单内；
    - `clear_key`：清掉运行时密钥，恢复使用环境变量 `AI_API_KEY`。
    """
    page_url = _page_url(request.form.get('stock_id', type=int))

    if request.form.get('clear_key'):
        ai_client.clear_runtime_key()
        flash('已清除本次运行录入的密钥，恢复使用环境变量 AI_API_KEY。', 'success')
        return redirect(page_url)

    key = (request.form.get('api_key') or '').strip()
    if key:
        ai_client.set_runtime_key(key)
        logger.info('已录入运行时 AI 密钥（不落库，仅本进程有效，脱敏=%s）',
                    ai_client.mask_key(key))

    model = (request.form.get('model') or '').strip()
    if model and not ai_client.is_allowed_model(model):
        flash('连通测试未执行：所选模型不在可选清单内', 'error')
        return redirect(page_url)

    result = ai_client.test_connection(model=model or None)
    prefix = '已保存密钥到本次运行（重启后失效）。' if key else ''
    if result['ok']:
        flash(f"{prefix}连通正常：模型 {result['model']}，{result['latency_ms']} ms，"
              f"消耗 {result['tokens']} tokens。", 'success')
    else:
        flash(f"{prefix}连通失败（{result['status']}）：{result['error']}", 'error')
    return redirect(page_url)
