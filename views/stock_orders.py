"""
订单相关视图
"""
import logging
import math
import re
import threading
import time

from flask import (Blueprint, flash, jsonify, redirect, render_template, request,
                   session, url_for)

from config import Config
from models.account_settings import resolve_bench_code
from models.stock_alarm import StockAlarm
from models.stock_indicator import StockIndicator, StockIndicatorConfig
from models.stock_kline import StockKline
from models.stock_master import StockMaster
from models.stock_pb import StockPb
from models.stock_pe import StockPe
from models.stock_valuation import StockStrategy, StockStrategyConfig
from models.stock_warehouse import StockWarehouse
from utils.decorators import login_required
from utils.access import can_manage, owner_scope
from utils.indicator_rules import (
    DEFAULT_THRESHOLDS,
    SUBTYPES,
    is_combo_hit,
    is_low_drawdown_hit,
)
from utils.strategy_rules import DEFAULT_PARAMS, market_label

logger = logging.getLogger(__name__)

# 创建订单蓝图
stock_bp = Blueprint('stock', __name__)

# 订单表单的数值字段统一校验：这些值最终都会成为告警阈值 / 目标价，
# 负数、NaN、inf、1e308 一旦入库就会让"当前价 >= 阈值"之类判定恒成立或溢出。
# 留空是合法的（NULL = 未设置），填了就必须是有限非负数。
FORM_NUMBER_FIELDS = (
    'target_pettm', 'target_pb', 'dividend_yield', 'sell_rate',
    'stock_valueone', 'stock_valuetwo', 'stock_valuethree',
    'pe_valueone', 'pe_valuetwo', 'pe_valuethree',
    'pb_valueone', 'pb_valuetwo', 'pb_valuethree',
)
MAX_FORM_NUMBER = 1e9
VALID_STATUSES = ('active', 'inactive')


def _validate_form_numbers():
    """校验本表单里出现的所有数值字段原始值；返回错误文案列表。"""
    errors = []
    for field in FORM_NUMBER_FIELDS:
        raw = (request.form.get(field) or '').strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            errors.append('%s 不是合法数字' % field)
            continue
        if not math.isfinite(value) or value < 0 or value > MAX_FORM_NUMBER:
            errors.append('%s 需为 0 ~ %g 之间的有限数值' % (field, MAX_FORM_NUMBER))
    return errors


def _validate_stock_identity(name, code):
    """订单名称 / 代码的格式校验：代码会被送进雪球、腾讯、东财行情接口。"""
    name = (name or '').strip()
    code = (code or '').strip()
    if not name or not code:
        return '订单名称和订单代码为必填项。'
    if len(name) > 100 or len(code) > 32:
        return '订单名称或订单代码过长。'
    if not re.fullmatch(r'[A-Za-z0-9.]+', code):
        return '订单代码只能包含字母、数字和点号。'
    return None

@stock_bp.route('/')
@login_required
def index():
    """
    订单主页，重定向到订单列表
    """
    return redirect(url_for('stock.stock_list'))

@stock_bp.route('/list', methods=['GET'])
@login_required
def stock_list():
    """
    订单列表页面（带分页功能）
    """
    # 获取分页参数
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)
    search_query = request.args.get('search', '', type=str)
    
    # 验证每页显示数量的有效性
    valid_per_page_options = [5, 10, 20, 50]
    if per_page not in valid_per_page_options:
        per_page = 10
    
    # 获取订单数据：scope = 可见范围（普通用户只看自己名下，管理员见全量）
    scope = owner_scope()
    stocks, total_count = StockMaster.get_all_with_details(
        owner_user_id=scope,
        page=page, 
        per_page=per_page, 
        search_query=search_query
    )

    # 52周最低价：一次批量取回本页订单，避免逐行查库
    lows_52w = StockKline.get_low_52w_batch([stock['id'] for stock in stocks])

    # 为每个股票添加K线信号信息
    is_admin = session.get('role') == 'admin'
    current_user_id = session.get('user_id')
    for stock in stocks:
        signal_type = StockKline.get_latest_signal(stock['id'])
        stock['kline_signal'] = signal_type
        stock['low_52w'] = lows_52w.get(stock['id'])
        stock['show_owner_marker'] = (
            is_admin
            and stock.get('user_id') is not None
            and stock['user_id'] != current_user_id
        )
    
    # 计算总页数
    total_pages = math.ceil(total_count / per_page) if per_page else 0

    # 获取订单统计信息
    from models.stock_monitor import monitor  # 导入监控实例
    stats = {
        'total': total_count,
        'active': StockMaster.count_by_status('active', owner_user_id=scope),
        'inactive': StockMaster.count_by_status('inactive', owner_user_id=scope),
        'alarm_active': StockMaster.count_alarm_active(owner_user_id=scope),
        'thread_count': threading.active_count(),  # 获取当前活跃线程数
        'monitor_running': monitor.is_running  # 获取监控是否运行的状态
    }
    
    return render_template(
        'stock_order_list.html', 
        stocks=stocks, 
        search_query=search_query,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        total_count=total_count,
        stats=stats
    )

@stock_bp.route('/create', methods=['GET', 'POST'])
@login_required
def create_stock():
    """
    创建订单页面
    """
    if request.method == 'POST':
        # 获取表单数据
        stock_name = (request.form.get('stock_name') or '').strip()
        stock_code = (request.form.get('stock_code') or '').strip()
        target_pettm = request.form.get('target_pettm', type=float)
        target_pb = request.form.get('target_pb', type=float)

        # 身份与数值字段先整体校验，非法值一律不落库（阈值会被监控循环反复使用）
        identity_error = _validate_stock_identity(stock_name, stock_code)
        number_errors = _validate_form_numbers()
        if identity_error or number_errors:
            flash('；'.join(([identity_error] if identity_error else []) + number_errors), 'error')
            return render_template('stock_order_form.html', form_action='create')
        
        # 检查订单代码是否已存在。**限定在自己名下**：同一代码允许被不同用户各持有一条
        existing_stock = StockMaster.get_by_stock_code(stock_code, owner_user_id=session['user_id'])
        if existing_stock:
            flash('订单代码已存在，请使用其他订单代码。', 'error')
            return render_template('stock_order_form.html', form_action='create')
        
        # 创建主订单记录（归属取当前登录用户，不接受客户端传值）
        new_stock = StockMaster.create(
            stock_name=stock_name,
            stock_code=stock_code,
            target_pettm=target_pettm,
            target_pb=target_pb,
            user_id=session['user_id']
        )
        
        if new_stock:
            # 获取刚刚创建的订单ID
            stock_id = new_stock.id
            
            # 创建关联的仓库记录（如果提供了相关数据）
            dividend_yield = request.form.get('dividend_yield', type=float)
            sell_rate = request.form.get('sell_rate', type=float)
            stock_valueone = request.form.get('stock_valueone', type=float)
            stock_valuetwo = request.form.get('stock_valuetwo', type=float)
            stock_valuethree = request.form.get('stock_valuethree', type=float)
            memo = request.form.get('memo', '')
            
            if dividend_yield or sell_rate or stock_valueone or stock_valuetwo or stock_valuethree or memo:
                StockWarehouse.create(
                    stock_master_id=stock_id,
                    dividend_yield=dividend_yield,
                    sell_rate=sell_rate,
                    stock_valueone=stock_valueone,
                    stock_valuetwo=stock_valuetwo,
                    stock_valuethree=stock_valuethree,
                    memo=memo
                )
            
            # 创建PE记录（如果提供了相关数据）
            pe_valueone = request.form.get('pe_valueone', type=float)
            pe_valuetwo = request.form.get('pe_valuetwo', type=float)
            pe_valuethree = request.form.get('pe_valuethree', type=float)
            pe_memo = request.form.get('pe_memo', '')
            
            if pe_valueone or pe_valuetwo or pe_valuethree or pe_memo:
                StockPe.create(
                    stock_master_id=stock_id,
                    pe_valueone=pe_valueone,
                    pe_valuetwo=pe_valuetwo,
                    pe_valuethree=pe_valuethree,
                    memo=pe_memo
                )
            
            # 创建PB记录（如果提供了相关数据）
            pb_valueone = request.form.get('pb_valueone', type=float)
            pb_valuetwo = request.form.get('pb_valuetwo', type=float)
            pb_valuethree = request.form.get('pb_valuethree', type=float)
            pb_memo = request.form.get('pb_memo', '')
            
            if pb_valueone or pb_valuetwo or pb_valuethree or pb_memo:
                StockPb.create(
                    stock_master_id=stock_id,
                    pb_valueone=pb_valueone,
                    pb_valuetwo=pb_valuetwo,
                    pb_valuethree=pb_valuethree,
                    memo=pb_memo
                )
            
            flash('订单创建成功！', 'success')
            return redirect(url_for('stock.stock_list'))
        else:
            flash('订单创建失败，请重试。', 'error')
    
    return render_template('stock_order_form.html', form_action='create')

def _form_context(stock):
    """
    订单表单所需的完整上下文（stock + warehouse + pe + pb）。

    校验失败时也必须带全：模板里 pe_memo / pb_memo 是隐藏字段回传原值，
    缺了 pe_record / pb_record 会渲染成空串，用户改完再提交就把已有备注清空。
    """
    stock_id = stock.get('id') if isinstance(stock, dict) else None
    return {
        'stock': stock,
        'warehouse': StockWarehouse.get_by_stock_master_id(stock_id) if stock_id else None,
        'pe_record': StockPe.get_by_stock_master_id(stock_id) if stock_id else None,
        'pb_record': StockPb.get_by_stock_master_id(stock_id) if stock_id else None,
    }


@stock_bp.route('/edit/<int:id>', methods=['GET', 'POST'])
@login_required
def edit_stock(id):
    """
    编辑订单页面
    """
    stock = StockMaster.get_by_id(id)
    # 越权防护（2026-10-26 多用户数据隔离）：不属于当前用户的订单按"不存在"处理，
    # 不回显"存在但你看不了"，避免把别人的订单存在性泄露出去
    if not stock or not can_manage(stock):
        flash('订单不存在或无权访问。', 'error')
        return redirect(url_for('stock.stock_list'))
    
    if request.method == 'POST':
        # 获取表单数据
        stock_name = (request.form.get('stock_name') or '').strip()
        stock_code = (request.form.get('stock_code') or '').strip()
        target_pettm = request.form.get('target_pettm', type=float)
        target_pb = request.form.get('target_pb', type=float)
        status = request.form.get('status', 'active')

        # 身份、数值、状态全部先校验：status 是 ENUM 列，非法值在严格模式下写库直接失败
        identity_error = _validate_stock_identity(stock_name, stock_code)
        number_errors = _validate_form_numbers()
        if status not in VALID_STATUSES:
            number_errors.append('订单状态只能是 active 或 inactive')
        if identity_error or number_errors:
            flash('；'.join(([identity_error] if identity_error else []) + number_errors), 'error')
            return render_template('stock_order_form.html', form_action='edit', **_form_context(stock))

        # 检查订单代码是否与其他记录冲突。查重范围必须是**目标订单归属人**
        # （管理员编辑他人订单时，用当前登录者的 scope 会漏判重复代码）。
        owner_id = stock.get('user_id') if isinstance(stock, dict) else getattr(stock, 'user_id', None)
        existing_stock = StockMaster.get_by_stock_code(stock_code, owner_user_id=owner_id)
        if existing_stock and existing_stock.id != id:
            flash('订单代码已存在，请使用其他订单代码。', 'error')
            return render_template('stock_order_form.html', form_action='edit', **_form_context(stock))
        
        # 更新主订单记录
        update_success = StockMaster.update(
            id=id,
            stock_name=stock_name,
            stock_code=stock_code,
            target_pettm=target_pettm,
            target_pb=target_pb,
            status=status
        )
        
        if update_success:
            # 更新或创建仓库记录
            dividend_yield = request.form.get('dividend_yield', type=float)
            sell_rate = request.form.get('sell_rate', type=float)
            stock_valueone = request.form.get('stock_valueone', type=float)
            stock_valuetwo = request.form.get('stock_valuetwo', type=float)
            stock_valuethree = request.form.get('stock_valuethree', type=float)
            memo = request.form.get('memo', '')
            
            warehouse = StockWarehouse.get_by_stock_master_id(id)
            if warehouse:
                # 更新现有记录
                StockWarehouse.update_by_stock_master_id(
                    stock_master_id=id,
                    dividend_yield=dividend_yield,
                    sell_rate=sell_rate,
                    stock_valueone=stock_valueone,
                    stock_valuetwo=stock_valuetwo,
                    stock_valuethree=stock_valuethree,
                    memo=memo
                )
            else:
                # 创建新记录
                StockWarehouse.create(
                    stock_master_id=id,
                    dividend_yield=dividend_yield,
                    sell_rate=sell_rate,
                    stock_valueone=stock_valueone,
                    stock_valuetwo=stock_valuetwo,
                    stock_valuethree=stock_valuethree,
                    memo=memo
                )
            
            # 更新或创建PE记录
            pe_valueone = request.form.get('pe_valueone', type=float)
            pe_valuetwo = request.form.get('pe_valuetwo', type=float)
            pe_valuethree = request.form.get('pe_valuethree', type=float)
            pe_memo = request.form.get('pe_memo', '')
            
            pe_record = StockPe.get_by_stock_master_id(id)
            if pe_record:
                # 更新现有记录
                StockPe.update_by_stock_master_id(
                    stock_master_id=id,
                    pe_valueone=pe_valueone,
                    pe_valuetwo=pe_valuetwo,
                    pe_valuethree=pe_valuethree,
                    memo=pe_memo
                )
            else:
                # 创建新记录
                StockPe.create(
                    stock_master_id=id,
                    pe_valueone=pe_valueone,
                    pe_valuetwo=pe_valuetwo,
                    pe_valuethree=pe_valuethree,
                    memo=pe_memo
                )
            
            # 更新或创建PB记录
            pb_valueone = request.form.get('pb_valueone', type=float)
            pb_valuetwo = request.form.get('pb_valuetwo', type=float)
            pb_valuethree = request.form.get('pb_valuethree', type=float)
            pb_memo = request.form.get('pb_memo', '')
            
            pb_record = StockPb.get_by_stock_master_id(id)
            if pb_record:
                # 更新现有记录
                StockPb.update_by_stock_master_id(
                    stock_master_id=id,
                    pb_valueone=pb_valueone,
                    pb_valuetwo=pb_valuetwo,
                    pb_valuethree=pb_valuethree,
                    memo=pb_memo
                )
            else:
                # 创建新记录
                StockPb.create(
                    stock_master_id=id,
                    pb_valueone=pb_valueone,
                    pb_valuetwo=pb_valuetwo,
                    pb_valuethree=pb_valuethree,
                    memo=pb_memo
                )
            
            flash('订单更新成功！', 'success')
            return redirect(url_for('stock.stock_list'))
        else:
            flash('订单更新失败，请重试。', 'error')
            # 重新渲染表单页面，让用户重新尝试（同样要带全上下文，否则备注隐藏字段会变空）
            return render_template('stock_order_form.html', form_action='edit', **_form_context(stock))
    
    return render_template(
        'stock_order_form.html', 
        form_action='edit', 
        **_form_context(stock)
    )

@stock_bp.route('/delete/<int:id>', methods=['POST'])
@login_required
def delete_stock(id):
    """
    删除订单
    """
    stock = StockMaster.get_by_id(id)
    # 越权防护（2026-10-26 多用户数据隔离）：不属于当前用户的订单按"不存在"处理，
    # 不回显"存在但你看不了"，避免把别人的订单存在性泄露出去
    if not stock or not can_manage(stock):
        flash('订单不存在或无权访问。', 'error')
        return redirect(url_for('stock.stock_list'))
    
    # 删除主订单记录（由于设置了外键约束ON DELETE CASCADE，关联记录也会被自动删除）
    if StockMaster.delete(id):
        flash('订单删除成功！', 'success')
    else:
        flash('订单删除失败。', 'error')
    
    return redirect(url_for('stock.stock_list'))

def _safe_list_url():
    """
    跳转回订单列表，并尽量保留分页 / 搜索参数。

    next 只允许本站内的相对路径，杜绝开放重定向（拒绝 //host、://、反斜杠变体）。
    """
    nxt = (request.form.get('next') or '').strip()
    if nxt.startswith('/') and not nxt.startswith('//') and '\\' not in nxt and '://' not in nxt:
        return nxt
    return url_for('stock.stock_list')


@stock_bp.route('/toggle_status/<int:id>', methods=['POST'])
@login_required
def toggle_status(id):
    """
    切换订单的监控状态（active <-> inactive），供列表页内联开关使用。

    目标状态由服务端读取当前值后取反得出，不接受客户端传值，避免写入非法状态。
    """
    stock = StockMaster.get_by_id(id)
    # 越权防护（2026-10-26 多用户数据隔离）：详见 edit_stock 的同款注释
    if not stock or not can_manage(stock):
        flash('订单不存在或无权访问。', 'error')
        return redirect(_safe_list_url())

    # get_by_id 返回的是 dict 行（BaseModel.execute_query 结果），不是模型对象
    current_status = stock.get('status')
    new_status = 'inactive' if current_status == 'active' else 'active'
    try:
        updated = StockMaster.update(id, status=new_status)
    except Exception:
        logger.exception('切换订单状态失败: id=%s', id)
        updated = False

    if updated:
        logger.info('订单状态切换: id=%s, %s -> %s', id, current_status, new_status)
        flash('已切换为%s。' % ('监控中' if new_status == 'active' else '已暂停'), 'success')
    else:
        flash('状态切换失败，请稍后重试。', 'error')

    return redirect(_safe_list_url())


# 指标阈值表单：字段 -> (中文名, 下界, 上界)。顺序即表单顺序（长期在前、短期在后）
INDICATOR_THRESHOLD_FIELDS = (
    ('low52w_near_pct', '52 周新低阈值', 0.1, 100),
    ('drawdown_52w_pct', '52 周回撤阈值', 0.1, 100),
    ('rs20_pct', '20 日跑输阈值', 0.1, 100),
    ('rs5_ratio', '5 日倍数阈值', 0.1, 20),
    ('rs5_min_drop_pct', '个股最小跌幅', 0, 100),
    ('rs5_min_bench_drop_pct', '基准最小跌幅', 0, 100),
)

# 选股策略个股覆盖字段：(字段名, 标签, 下限, 上限)。
# 整数型门槛（min_history_days / val_min_hits / short_min_hits / rel_weak_window）
# 留全局统一不改——结构变更成本高，个股改门槛容易出意料外行为。
STRATEGY_PARAM_FIELDS = (
    ('cheap_percentile', '估值便宜分位', 0.1, 99),
    ('drawdown_normal_pct', 'A股回撤阈值(%)', 0.1, 100),
    ('drawdown_global_pct', '全球标的回撤阈值(%)', 0.1, 100),
    ('rebound_confirm_pct', '反弹确认(%)', 0.1, 100),
    ('rel_weak_pct', '20日跑输基准(百分点)', 0.1, 100),
    ('panic_k', '恐慌波动倍数', 0.1, 20),
    ('panic_window', '恐慌观察窗口(日)', 1, 30),
    ('panic_vol_lookback', '波动基准窗口(日)', 5, 250),
)


def _global_indicator_thresholds():
    """
    全局指标阈值：`config.IND_*`，缺失时用 `utils.indicator_rules.DEFAULT_THRESHOLDS` 兜底。

    做成函数而非常量：配置可能在测试里被替换，读一次性的常量会错过。
    """
    values = {}
    for key, _label, _low, _high in INDICATOR_THRESHOLD_FIELDS:
        values[key] = getattr(Config, 'IND_' + key.upper(), DEFAULT_THRESHOLDS[key])
    return values


def _global_strategy_params():
    """
    全局策略参数：`config.VAL_*`，缺失时用 `utils.strategy_rules.DEFAULT_PARAMS` 兜底。

    与 `_global_indicator_thresholds` 同理做成函数（010 选股策略页面展示用）。
    """
    values = {}
    for key in DEFAULT_PARAMS:
        values[key] = getattr(Config, 'VAL_' + key.upper(), DEFAULT_PARAMS[key])
    return values


def _parse_indicator_thresholds():
    """
    解析「指标告警」页签的表单。

    **留空 = 继承全局**（写 NULL），与 `stock_indicator_config` 的语义一致；
    越界或非法数值不落库，直接回错误提示。

    :return: (payload, errors)
    """
    payload, errors = {}, []
    for key, label, low, high in INDICATOR_THRESHOLD_FIELDS:
        raw = (request.form.get(key) or '').strip()
        if raw == '':
            payload[key] = None  # None → 数据库列写 NULL → 继承全局
            continue
        try:
            value = float(raw)
        except ValueError:
            errors.append(f'{label}必须是数字')
            continue
        if value < low or value > high:
            errors.append(f'{label}需在 {low} ~ {high} 之间')
            continue
        payload[key] = value
    return payload, errors


def _parse_strategy_params():
    """
    解析「选股策略」个股参数覆盖表单。

    **留空 = 继承全局**（写 NULL），与 `stock_strategy_config` 的语义一致；
    越界或非法数值不落库，直接回错误提示。

    :return: (payload, errors)
    """
    payload, errors = {}, []
    for key, label, low, high in STRATEGY_PARAM_FIELDS:
        raw = (request.form.get(key) or '').strip()
        if raw == '':
            payload[key] = None  # NULL → 全局
            continue
        try:
            value = float(raw)
        except ValueError:
            errors.append(f'{label}必须是数字')
            continue
        if value < low or value > high:
            errors.append(f'{label}需在 {low} ~ {high} 之间')
            continue
        payload[key] = value
    return payload, errors


def _range_position(indicator):
    """
    现价在 52 周区间中的位置（0~100），供页面的区间条使用。

    :return: 数据缺失或区间退化（高 == 低）时返回 None，模板渲染成空条而不是 0%
    """
    try:
        low = float(indicator.get('low52w'))
        high = float(indicator.get('high52w'))
        price = float(indicator.get('price'))
    except (TypeError, ValueError):
        return None
    if high <= low:
        return None
    return max(0.0, min(100.0, (price - low) / (high - low) * 100))


@stock_bp.route('/indicator')
@login_required
def indicator_list():
    """
    指标监控总览（006）：每个标的最新一条快照 + **组合信号**结论。

    只读的最新快照，不触发任何行情请求；缺数据的标的显示为「未采集」而不是 0%，
    避免把「没数据」渲染成「健康」。

    页面展示两条告警口径的结论（2026-11-02 起）：
    ① 四项是否同时满足（AND）→ `combo`；② 52 周新低 + 52 周回撤 是否同时满足 → `low_drawdown`。
    四条 flag 仍逐项落库（便于排查），但不再单独展示其命中角标——
    单条件命中率太高，展示出来会让用户误以为是告警依据。

    分页与订单列表同口径（`?page=` / `?per_page=`，默认每页 10 条）。
    KPI 里只有「监控标的」是全量（`get_all` 返回的 total），命中 / 未采集是**本页**口径。
    """
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)
    search_query = request.args.get('search', '', type=str).strip()
    if per_page not in (5, 10, 20, 50):
        per_page = 10

    try:
        stocks, total_count = StockMaster.get_all(owner_user_id=owner_scope(),
                                                 page=page, per_page=per_page,
                                                 search_query=search_query or None)
    except Exception:
        logger.exception('加载指标监控列表失败')
        flash('加载订单列表失败，请稍后重试。', 'error')
        stocks, total_count = [], 0

    total_pages = math.ceil(total_count / per_page) if per_page else 0

    stock_ids = [stock['id'] for stock in stocks]
    latest_rows = StockIndicator.get_latest_batch(stock_ids)
    # 单标的阈值覆盖（弹窗回填用），一次 IN 查询取回，避免逐标 N+1
    config_map = StockIndicatorConfig.get_map(stock_ids)

    rows = []
    summary = {'total': total_count, 'collected': 0, 'combo_hits': 0,
               'low_drawdown_hits': 0, 'latest_date': None}
    is_admin = session.get('role') == 'admin'
    current_user_id = session.get('user_id')
    for stock in stocks:
        stock['show_owner_marker'] = (
            is_admin
            and stock.get('user_id') is not None
            and stock['user_id'] != current_user_id
        )
        indicator = latest_rows.get(stock['id'])
        if not indicator:
            rows.append({'stock': stock, 'indicator': None, 'combo': False,
                         'low_drawdown': False})
            continue

        flags = {sub: indicator.get(f'flag_{sub}') for sub in SUBTYPES}
        combo = is_combo_hit(flags)
        # 与监控发信同口径：四项全中按 combo 展示，否则看「新低 + 回撤」是否同时成立
        low_drawdown = (not combo) and is_low_drawdown_hit(flags)
        summary['collected'] += 1
        summary['combo_hits'] += 1 if combo else 0
        summary['low_drawdown_hits'] += 1 if low_drawdown else 0

        trade_date = indicator.get('trade_date')
        trade_date_text = trade_date.strftime('%Y-%m-%d') if hasattr(trade_date, 'strftime') \
            else str(trade_date or '')
        if trade_date_text and trade_date_text > (summary['latest_date'] or ''):
            summary['latest_date'] = trade_date_text

        rows.append({'stock': stock, 'indicator': indicator, 'combo': combo,
                     'low_drawdown': low_drawdown,
                     'trade_date_text': trade_date_text,
                     'range_pos': _range_position(indicator)})

    return render_template(
        'indicator_list.html',
        rows=rows,
        summary=summary,
        page=page,
        per_page=per_page,
        search_query=search_query,
        total_pages=total_pages,
        total_count=total_count,
        global_thresholds=_global_indicator_thresholds(),
        config_map=config_map,
        ind_enabled=getattr(Config, 'IND_ENABLED', True),
        # 与监控发信/采集同源：账户设置 > IND_BENCH > 沪深300
        bench_code=resolve_bench_code(),
        cooldown_hours=getattr(Config, 'IND_COOLDOWN_HOURS', 24),
    )


@stock_bp.route('/strategy')
@login_required
def strategy_list():
    """
    选股策略总览（010 估值+超跌双层选股）：每个标的最新一条策略快照 + 双层结论。

    只读的最新快照，不触发任何行情请求；缺数据的标的显示为「未采集」，
    估值历史不足 1 年（约 250 个交易日）的标的显示「历史不足」——
    这是冷启动期的预期状态（估值组整组判 False），不是故障。

    分页与订单/指标列表同口径（`?page=` / `?per_page=`，默认每页 10 条）。
    KPI 里只有「监控标的」是全量，命中 / 历史不足是**本页**口径。
    """
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)
    search_query = request.args.get('search', '', type=str).strip()
    if per_page not in (5, 10, 20, 50):
        per_page = 10

    try:
        stocks, total_count = StockMaster.get_all(owner_user_id=owner_scope(),
                                                  page=page, per_page=per_page,
                                                  search_query=search_query or None)
    except Exception:
        logger.exception('加载选股策略列表失败')
        flash('加载订单列表失败，请稍后重试。', 'error')
        stocks, total_count = [], 0

    total_pages = math.ceil(total_count / per_page) if per_page else 0

    stock_ids = [stock['id'] for stock in stocks]
    latest_rows = StockStrategy.get_latest_batch(stock_ids)
    # 行内弹窗回填用，一次 IN 查询，避免逐标 N+1
    pe_map = StockPe.get_map(stock_ids)
    pb_map = StockPb.get_map(stock_ids)
    config_map = StockIndicatorConfig.get_map(stock_ids)
    strategy_map = StockStrategyConfig.get_map(stock_ids)

    rows = []
    summary = {'total': total_count, 'collected': 0, 'combo_hits': 0,
               'history_short': 0, 'latest_date': None}
    is_admin = session.get('role') == 'admin'
    current_user_id = session.get('user_id')
    params = _global_strategy_params()
    for stock in stocks:
        stock['show_owner_marker'] = (
            is_admin
            and stock.get('user_id') is not None
            and stock['user_id'] != current_user_id
        )
        strategy = latest_rows.get(stock['id'])
        if not strategy:
            rows.append({'stock': stock, 'strategy': None})
            continue

        summary['collected'] += 1
        combo = bool(strategy.get('combo'))
        if combo:
            summary['combo_hits'] += 1
        # 历史不足（估值组前置门槛未过）单独计数：冷启动期多数标的处于该状态
        if (strategy.get('history_days') is not None
                and (strategy.get('history_days') or 0) < params.get('min_history_days')):
            summary['history_short'] += 1

        trade_date = strategy.get('trade_date')
        trade_date_text = trade_date.strftime('%Y-%m-%d') if hasattr(trade_date, 'strftime') \
            else str(trade_date or '')
        if trade_date_text and trade_date_text > (summary['latest_date'] or ''):
            summary['latest_date'] = trade_date_text

        rows.append({'stock': stock, 'strategy': strategy,
                     'combo': combo, 'trade_date_text': trade_date_text})

    return render_template(
        'strategy_list.html',
        rows=rows,
        summary=summary,
        page=page,
        per_page=per_page,
        search_query=search_query,
        total_pages=total_pages,
        total_count=total_count,
        global_params=params,
        val_enabled=getattr(Config, 'VAL_ENABLED', True),
        # 与监控判定同源：账户设置 > IND_BENCH > 沪深300
        bench_code=resolve_bench_code(),
        cooldown_hours=getattr(Config, 'VAL_COOLDOWN_HOURS', 24),
        market_label=market_label,
        # 行内弹窗回填用
        pe_map=pe_map,
        pb_map=pb_map,
        config_map=config_map,
        strategy_map=strategy_map,
        # 指标阈值弹窗占位提示需要全局 IND_* 阈值
        global_thresholds=_global_indicator_thresholds(),
        # 选股策略弹窗占位提示需要全局 VAL_* 参数
        global_strategy_params=params,
    )


@stock_bp.route('/alarm_settings', methods=['GET', 'POST'])
@login_required
def alarm_settings():
    """
    告警设置页面
    """
    if request.method == 'POST':
        stock_id = request.form.get('stock_id', type=int)
        alarm_type = request.form.get('alarm_type')  # 'warehouse', 'pe', 'pb', 'indicator'

        # 越权防护（2026-10-26）：目标订单必须属于当前用户，否则整次提交作废。
        # stock_id 由客户端表单提供，更要先验身再动手。
        target = StockMaster.get_by_id(stock_id) if stock_id else None
        if not target or not can_manage(target):
            # 指标监控页弹窗走 fetch 提交：回 JSON 状态码，避免把 302 误当成功
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': False, 'message': '订单不存在或无权修改其告警设置。'}), 403
            flash('订单不存在或无权修改其告警设置。', 'error')
            return redirect(url_for('stock.alarm_settings'))

        # warehouse / pe / pb 三个分支的数值字段会直接成为告警阈值：先整体校验，
        # 负数 / NaN / inf / 超大数一律拒绝，不要等监控循环拿去判定才出问题。
        if alarm_type in ('warehouse', 'pe', 'pb'):
            number_errors = _validate_form_numbers()
            if number_errors:
                message = '；'.join(number_errors)
                if request.headers.get('X-Requested-With') == 'fetch':
                    return jsonify({'ok': False, 'message': message}), 400
                flash(message, 'error')
                return redirect(url_for('stock.alarm_settings', stock_id=stock_id)
                                if stock_id else url_for('stock.alarm_settings'))

        if alarm_type == 'warehouse':
            dividend_yield = request.form.get('dividend_yield', type=float)
            sell_rate = request.form.get('sell_rate', type=float)
            stock_valueone = request.form.get('stock_valueone', type=float)
            stock_valuetwo = request.form.get('stock_valuetwo', type=float)
            stock_valuethree = request.form.get('stock_valuethree', type=float)
            memo = request.form.get('memo', '')
            
            # 检查是否存在仓库记录
            warehouse = StockWarehouse.get_by_stock_master_id(stock_id)
            if warehouse:
                # 更新现有记录
                StockWarehouse.update_by_stock_master_id(
                    stock_master_id=stock_id,
                    dividend_yield=dividend_yield,
                    sell_rate=sell_rate,
                    stock_valueone=stock_valueone,
                    stock_valuetwo=stock_valuetwo,
                    stock_valuethree=stock_valuethree,
                    memo=memo
                )
            else:
                # 创建新记录
                StockWarehouse.create(
                    stock_master_id=stock_id,
                    dividend_yield=dividend_yield,
                    sell_rate=sell_rate,
                    stock_valueone=stock_valueone,
                    stock_valuetwo=stock_valuetwo,
                    stock_valuethree=stock_valuethree,
                    memo=memo
                )
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': True, 'message': '持仓估值参数保存成功！'}), 200
            flash('持仓估值参数保存成功！', 'success')
        elif alarm_type == 'pe':
            pe_valueone = request.form.get('pe_valueone', type=float)
            pe_valuetwo = request.form.get('pe_valuetwo', type=float)
            pe_valuethree = request.form.get('pe_valuethree', type=float)
            pe_memo = request.form.get('pe_memo', '')
            
            # 检查是否存在PE记录
            pe_record = StockPe.get_by_stock_master_id(stock_id)
            if pe_record:
                # 更新现有记录
                StockPe.update_by_stock_master_id(
                    stock_master_id=stock_id,
                    pe_valueone=pe_valueone,
                    pe_valuetwo=pe_valuetwo,
                    pe_valuethree=pe_valuethree,
                    memo=pe_memo
                )
            else:
                # 创建新记录
                StockPe.create(
                    stock_master_id=stock_id,
                    pe_valueone=pe_valueone,
                    pe_valuetwo=pe_valuetwo,
                    pe_valuethree=pe_valuethree,
                    memo=pe_memo
                )
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': True, 'message': 'PE 估值设置保存成功！'}), 200
            flash('PE 估值设置保存成功！', 'success')
        elif alarm_type == 'pb':
            pb_valueone = request.form.get('pb_valueone', type=float)
            pb_valuetwo = request.form.get('pb_valuetwo', type=float)
            pb_valuethree = request.form.get('pb_valuethree', type=float)
            pb_memo = request.form.get('pb_memo', '')
            
            # 检查是否存在PB记录
            pb_record = StockPb.get_by_stock_master_id(stock_id)
            if pb_record:
                # 更新现有记录
                StockPb.update_by_stock_master_id(
                    stock_master_id=stock_id,
                    pb_valueone=pb_valueone,
                    pb_valuetwo=pb_valuetwo,
                    pb_valuethree=pb_valuethree,
                    memo=pb_memo
                )
            else:
                # 创建新记录
                StockPb.create(
                    stock_master_id=stock_id,
                    pb_valueone=pb_valueone,
                    pb_valuetwo=pb_valuetwo,
                    pb_valuethree=pb_valuethree,
                    memo=pb_memo
                )
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': True, 'message': 'PB 估值设置保存成功！'}), 200
            flash('PB 估值设置保存成功！', 'success')
        elif alarm_type == 'indicator':
            # 指标阈值：留空 = 继承全局；非法值不落库，直接回 error 提示
            payload, errors = _parse_indicator_thresholds()
            if not stock_id:
                errors.insert(0, '缺少标的，无法保存指标阈值')
            if errors:
                ok, message, status = False, '指标告警阈值未保存：' + '；'.join(errors), 400
            elif StockIndicatorConfig.upsert(stock_id, **payload):
                ok, message, status = True, '指标告警阈值保存成功！留空项继承全局默认。', 200
            else:
                ok, message, status = False, '指标告警阈值保存失败，请稍后重试。', 500
            # 指标监控页弹窗用 fetch 提交：回 JSON 不跳转，结果由页面内提示
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': ok, 'message': message}), status
            flash(message, 'success' if ok else 'error')
            # 回到「指标告警」页签本身，保存后不要跳回价格页签
            if stock_id:
                return redirect(url_for('stock.alarm_settings', stock_id=stock_id, tab='indicator'))
            return redirect(url_for('stock.alarm_settings', tab='indicator'))

        elif alarm_type == 'strategy':
            # 选股策略个股参数覆盖：留空=继承全局；非法值不落库
            payload, errors = _parse_strategy_params()
            if not stock_id:
                errors.insert(0, '缺少标的，无法保存策略参数')
            if errors:
                ok, message, status = False, '小熊策略参数未保存：' + '；'.join(errors), 400
            elif StockStrategyConfig.upsert(stock_id, **payload):
                ok, message, status = True, '小熊策略参数保存成功！留空项继承全局默认。', 200
            else:
                ok, message, status = False, '小熊策略参数保存失败，请稍后重试。', 500
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': ok, 'message': message}), status
            flash(message, 'success' if ok else 'error')
            if stock_id:
                return redirect(url_for('stock.strategy_list'))
            return redirect(url_for('stock.strategy_list'))

        else:
            # 未知 alarm_type：所有分支都没命中，什么都没写库，绝不能提示"保存成功"
            message = '未知的告警类型，未保存任何设置。'
            if request.headers.get('X-Requested-With') == 'fetch':
                return jsonify({'ok': False, 'message': message}), 400
            flash(message, 'error')
            return redirect(url_for('stock.alarm_settings', stock_id=stock_id)
                            if stock_id else url_for('stock.alarm_settings'))

        # warehouse / pe / pb 分支已各自 flash 过具体文案，不再补一条重复的泛化提示
        # 如果有指定的股票ID，重定向回该股票的告警设置页面
        if stock_id:
            return redirect(url_for('stock.alarm_settings', stock_id=stock_id))
        else:
            return redirect(url_for('stock.alarm_settings'))
    
    # 检查是否指定了特定的股票ID
    stock_id = request.args.get('stock_id', type=int)
    
    # 告警设置页改为搜索式交互：只加载指定的那只股票，不再铺全量列表
    stocks_with_settings = []
    if stock_id:
        # 获取指定的股票信息
        stock = StockMaster.get_by_id(stock_id)
        if stock and not can_manage(stock):
            # 别人的订单：当成不存在，不报错也不泄露其存在性
            stock = None
        if stock:
            # 获取指定股票的关联设置
            warehouse = StockWarehouse.get_by_stock_master_id(stock_id)
            pe_record = StockPe.get_by_stock_master_id(stock_id)
            pb_record = StockPb.get_by_stock_master_id(stock_id)
            indicator_config = StockIndicatorConfig.get_by_stock_master_id(stock_id)
            
            # 将现价从 warehouse 复制到 stock 对象，方便模板统一使用
            if warehouse and warehouse.current_price is not None:
                stock['current_price'] = float(warehouse.current_price)
            else:
                stock['current_price'] = 0
            
            stocks_with_settings = [{
                'stock': stock,
                'warehouse': warehouse,
                'pe_record': pe_record,
                'pb_record': pb_record,
                'indicator_config': indicator_config
            }]
    
    return render_template('alarm_settings.html',
                           stocks_with_settings=stocks_with_settings,
                           stock_id=stock_id,
                           global_thresholds=_global_indicator_thresholds(),
                           indicator_cooldown_hours=getattr(Config, 'IND_COOLDOWN_HOURS', 24))


@stock_bp.route('/alarm/api/search')
@login_required
def alarm_search_api():
    """
    告警设置页标的搜索 API：按名称或代码服务端真查库，返回搜索结果。
    
    与 AI 分析页的搜索 API 类似，但跳转地址指向告警设置页。
    """
    keyword = (request.args.get('q') or '').strip()
    if not keyword:
        return jsonify({'items': [], 'total': 0, 'truncated': False})
    keyword = keyword[:32]  # 截断防刷

    try:
        rows, total = StockMaster.get_all(page=1, per_page=12,
                                          search_query=keyword,
                                          owner_user_id=owner_scope())
    except Exception:
        logger.exception('搜索标的失败 keyword=%s', keyword)
        return jsonify({'items': [], 'total': 0, 'truncated': False,
                        'error': '搜索失败，请稍后重试'}), 500

    rows = rows or []
    total = int(total or 0)
    
    # 构建返回数据
    items = []
    for row in rows:
        sid = row.get('id')
        # 获取现价
        price = None
        try:
            warehouse = StockWarehouse.get_by_stock_master_id(sid)
            if warehouse and warehouse.current_price is not None:
                price = float(warehouse.current_price)
        except Exception:
            pass
        if price is None:
            try:
                indicator = StockIndicator.get_latest(sid)
                if indicator and hasattr(indicator, 'price'):
                    price = float(indicator.price)
            except Exception:
                pass
        
        items.append({
            'id': sid,
            'name': row.get('stock_name') or '',
            'code': row.get('stock_code') or '',
            'price': price,
            'url': url_for('stock.alarm_settings', stock_id=sid),
        })
    
    return jsonify({
        'items': items,
        'total': total,
        'truncated': total > len(items),
    })

@stock_bp.route('/recent_alarms')
@login_required
def recent_alarms():
    """
    查看最近的告警记录（带搜索、筛选和分页功能）
    """
    # 获取分页和筛选参数
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)
    search_query = request.args.get('search', '', type=str)
    start_date = request.args.get('start_date', '', type=str)
    end_date = request.args.get('end_date', '', type=str)
    
    # 验证每页显示数量的有效性
    valid_per_page_options = [5, 10, 20, 50]
    if per_page not in valid_per_page_options:
        per_page = 10
    
    # 获取告警数据：告警没有自己的归属列，靠 JOIN stock_master 继承订单归属
    alarms, total_count = StockAlarm.get_all_alarms(
        owner_user_id=owner_scope(),
        page=page,
        per_page=per_page,
        search_query=search_query,
        start_date=start_date,
        end_date=end_date
    )
    
    # 计算总页数
    total_pages = math.ceil(total_count / per_page) if per_page else 0

    return render_template(
        'recent_alarms.html',
        alarms=alarms,
        total_count=total_count,
        total_pages=total_pages,
        page=page,
        per_page=per_page,
        search_query=search_query,
        start_date=start_date,
        end_date=end_date,
        alarm_stats=StockAlarm.get_stats(owner_user_id=owner_scope())
    )

@stock_bp.route('/refresh_quotes', methods=['POST'])
@login_required
def refresh_quotes():
    """
    刷新**当前页**订单的行情（列表页「刷新行情」按钮）。

    只查库：监控线程在后台持续采集并落库，这里重新读取即可，**不请求雪球**——
    一次点击打几十次外部请求既慢又容易触发限流，而且库里本来就是最新的。

    入参：JSON {'ids': [...]}（前端传当前页可见行的 ID）
    """
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get('ids') or []
    # 只接受正整数，并限制规模（防止构造超大请求把整表拉出来）
    ids = [int(i) for i in raw_ids if str(i).isdigit()][:200]

    # 归属过滤：传进来的 id 里有别人的订单也只会拿到空结果，不会泄露行情
    quotes = StockMaster.get_quotes_by_ids(ids, owner_user_id=owner_scope())
    return jsonify({
        'quotes': quotes,
        'updated_at': time.strftime('%H:%M:%S'),
    })


@stock_bp.route('/api/system_status')
@login_required
def api_system_status():
    """
    API接口：系统运行状态（监控 / 交易时段 / 告警冷却 / 雪球行情源）。

    供侧栏底部与顶栏徽标定时刷新：这些状态会随时间变化（例如进入午间休市），
    不刷新整页也要跟着变。文案与首屏渲染共用 utils.system_status。
    """
    from models.stock_monitor import monitor  # 延迟导入，避免与 models 层的循环依赖
    from utils.system_status import build_system_status

    return jsonify(build_system_status(monitor))


@stock_bp.route('/api/kline/<int:stock_id>')
@login_required
def api_kline_data(stock_id):
    """
    API接口：获取股票的K线数据
    """
    try:
        from models.stock_kline import StockKline

        # 越权防护（2026-10-26）：K 线跟着订单走，不是自己的订单不给数据
        stock = StockMaster.get_by_id(stock_id)
        if not stock or not can_manage(stock):
            logger.warning('越权访问 K 线数据: stock_id=%s user_id=%s',
                           stock_id, session.get('user_id'))
            return jsonify({'success': False, 'error': '无权访问该标的'}), 403

        # 从数据库获取最近30天的K线数据
        query = """
        SELECT trade_date, close_price, ma5, ma10, ma30, signal_type
        FROM stock_kline
        WHERE stock_master_id = %s
        ORDER BY trade_date DESC
        LIMIT 60
        """
        
        from database import get_connection
        import pymysql
        
        conn = get_connection()
        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cursor:
                cursor.execute(query, (stock_id,))
                klines = cursor.fetchall()
                
                # 反转列表，使日期从早到晚
                klines.reverse()
                
                # 格式化日期
                for kline in klines:
                    if kline['trade_date']:
                        kline['trade_date'] = kline['trade_date'].strftime('%Y-%m-%d')
        finally:
            conn.close()
        
        return jsonify({
            'success': True,
            'klines': klines
        })
    
    except Exception:
        # 异常原文（SQL / 连接串 / 驱动细节）只进日志，不回显给浏览器
        logger.exception('获取 K 线数据失败: stock_id=%s', stock_id)
        return jsonify({
            'success': False,
            'error': '获取K线数据失败，请稍后重试'
        }), 500