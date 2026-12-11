"""
应用入口。

D-05 修复：
- debug 不再硬编码 True，改由环境变量 FLASK_DEBUG 控制，默认关闭；
- 使用 reloader 时只在子进程中启动监控线程，避免父/子进程各拉起一个监控线程；
- start_monitoring() 本身幂等，重复调用不会产生第二个线程。

D-11 修复：日志同时输出到控制台与文件（原来仅在非 debug 时挂文件 handler，
实际等于从不落盘）。
"""
import logging
import os
import time

import click
from flask import Flask, has_request_context, jsonify, redirect, render_template, request, session, url_for
from flask_wtf.csrf import CSRFError, CSRFProtect

from config import Config, validate_runtime_settings
from database import get_connection, init_database
from models.stock_monitor import monitor
from utils.logging_config import setup_logging
from views.ai_analysis import ai_bp
from views.auth import auth_bp
from views.market import market_bp
from views.stock_orders import stock_bp

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 启动即初始化日志，保证后续模块的 logger 生效。
# 级别优先取 LOG_LEVEL 环境变量（debug 模式强制 DEBUG），日志目录由 logging_config 决定（默认本文件同级 logs/）。
setup_logging(level='DEBUG' if Config.DEBUG else None)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config.from_object(Config)

# 全站 CSRF 防护（2026-11-17，T-06）：Flask-WTF 早已在 requirements 里但从未启用，
# 所有 POST 表单与 fetch 写操作都没有跨站请求伪造防护。启用后：
# - 模板表单必须带 `{{ csrf_token() }}` 隐藏域（已逐模板补齐）；
# - fetch 发 POST 必须带 `X-CSRFToken` 头（theme.js 统一从 meta 标签取）；
# - GET / healthz 等只读端点不受影响（CSRFProtect 只校验写方法）。
csrf = CSRFProtect(app)

# 注册蓝图
app.register_blueprint(auth_bp)
app.register_blueprint(stock_bp, url_prefix='/stock')
# AI 分析（007）：/stock/ai/...，与订单页同域便于共用侧栏与静态资源
app.register_blueprint(ai_bp, url_prefix='/stock/ai')
# 市场成交额（009）：/stock/market/...，侧栏「行情」大项
app.register_blueprint(market_bp, url_prefix='/stock/market')


@app.template_global('static_url')
def static_url(filename):
    """
    静态资源 URL（**带版本号**）。

    Flask 对 static 目录的响应不带明确的 max-age，浏览器会用启发式缓存——
    改了 CSS/JS 之后用户拿到的仍是旧文件，表现为"按钮点了没反应"。
    这里按文件 mtime 拼 `?v=`：文件一改 URL 就变，强制拉新。

    模板里统一用 `{{ static_url('js/theme.js') }}`，**不要**直接 `url_for('static', ...)`。
    """
    path = os.path.join(app.static_folder or 'static', filename)
    try:
        version = int(os.path.getmtime(path))
    except OSError:
        version = 0
    return url_for('static', filename=filename, v=version)


@app.context_processor
def inject_system_status():
    """全局注入系统运行状态：侧栏底部与顶栏徽标**首屏就有值**（无空白闪烁）。

    文案与 /stock/api/system_status 共用 utils.system_status，保证首屏与轮询更新一致。

    另外注入侧栏导航徽标 `nav_badges`（「指标监控」条数）：只在已登录时查库
    （未登录不渲染侧栏，没必要查）；查询失败由模型降级为 0，模板据此隐藏徽标。
    """
    from utils.system_status import build_system_status
    from utils.access import is_admin

    nav_badges = {'indicator': 0, 'strategy': 0}
    # `session` 依赖请求上下文：`render_template_string` 只在 app 上下文里跑时不能碰它
    if has_request_context() and session.get('user_id'):
        from models.stock_alarm import StockAlarm
        from utils.access import owner_scope

        # 徽标也只数自己名下的标的（多用户数据隔离）
        nav_badges['indicator'] = StockAlarm.count_recent_indicator(24, owner_user_id=owner_scope())
        nav_badges['strategy'] = StockAlarm.count_recent_strategy(24, owner_user_id=owner_scope())

    return {
        'system_status': build_system_status(monitor),
        'nav_badges': nav_badges,
        # AI 参数 / 密钥是全局配置，模板据此对普通用户隐藏入口（端点本身也有 is_admin 校验）
        'is_admin': is_admin(),
    }


def bootstrap_database():
    """初始化数据库结构；失败时记录错误但不阻断应用启动（便于先看页面）。"""
    if init_database():
        logger.info('数据库结构检查完成')
    else:
        logger.error('数据库结构检查失败，相关页面将无法正常使用')


bootstrap_database()

# 白名单端点：不要求登录。healthz 是给容器 / K8s 探针用的只读端点，
# 不能要求登录（探针没有会话），也不能被 CSRF 拦截（GET 不涉及）。
PUBLIC_ENDPOINTS = frozenset({'auth.login', 'auth.register', 'static', 'healthz'})


@app.before_request
def require_login():
    """全局登录拦截，作为 @login_required 之外的第二道防线。"""
    if request.endpoint not in PUBLIC_ENDPOINTS and 'user_id' not in session:
        return redirect(url_for('auth.login'))


@app.route('/')
def index():
    """主页路由。"""
    return redirect(url_for('stock.stock_list'))


@app.errorhandler(CSRFError)
def csrf_error(error): 
    """CSRF 校验失败：400 + 明确提示，不暴露内部细节。"""
    logger.warning('CSRF 校验失败: %s %s', request.method, request.url)
    return render_template(
        'error.html',
        error_message='请求校验失败',
        error_description='页面可能已停留过久，请刷新后重试（CSRF 保护已启用）。',
    ), 400


@app.route('/healthz')
def healthz():
    """
    健康检查（容器 / K8s 探针，2026-11-17）：**不要求登录**。

    - 200：数据库可达且监控线程在跑；
    - 503：任一核心项异常（数据库不可达 / 监控线程未运行）；
    - 配置了 `HEALTHZ_TOKEN` 时必须带 `?token=` 或 `X-Health-Token` 头，
      否则按 404 处理——不向未授权探测暴露端点存在性。
    """
    token_required = (Config.HEALTHZ_TOKEN or '').strip()
    if token_required:
        provided = (request.args.get('token') or request.headers.get('X-Health-Token') or '').strip()
        if provided != token_required:
            return render_template(
                'error.html',
                error_message='页面未找到',
                error_description='您访问的页面不存在，请检查URL是否正确',
            ), 404

    checks = {}

    # 数据库：真取一条连接执行 SELECT 1，而不是只看配置
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute('SELECT 1')
                cursor.fetchone()
        finally:
            conn.close()
        checks['db'] = {'ok': True}
    except Exception:
        logger.exception('健康检查：数据库连接失败')
        checks['db'] = {'ok': False, 'detail': 'database unreachable'}

    # 监控线程：MONITOR_ENABLED=0 时不算故障（部署约定单实例关监控）
    monitor_ok = bool(monitor.is_running) or not Config.MONITOR_ENABLED
    checks['monitor'] = {'ok': monitor_ok,
                         'detail': 'running' if monitor.is_running else 'stopped'}

    healthy = all(item['ok'] for item in checks.values())
    payload = {
        'status': 'ok' if healthy else 'degraded',
        'checks': checks,
        'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    return jsonify(payload), (200 if healthy else 503)


@app.errorhandler(403)
def forbidden_error(error):
    logger.warning('403 越权访问: %s', request.url)
    return render_template(
        'error.html',
        error_message='没有访问权限',
        error_description='您没有权限访问该页面',
    ), 403


@app.errorhandler(404)
def not_found_error(error):
    logger.warning('404 页面未找到: %s', request.url)
    return render_template(
        'error.html',
        error_message='页面未找到',
        error_description='您访问的页面不存在，请检查URL是否正确',
    ), 404


@app.errorhandler(500)
def internal_error(error):
    logger.exception('服务器内部错误: %s', request.url)
    return render_template(
        'error.html',
        error_message='服务器内部错误',
        error_description='服务器遇到了问题，请稍后重试或联系管理员',
    ), 500


def start_monitoring_on_startup():
    """
    启动监控服务。

    使用 Werkzeug reloader 时，父进程负责监视文件变化、子进程才真正提供服务，
    因此只在子进程中启动监控线程，避免出现两个监控线程。
    """
    if not Config.MONITOR_ENABLED:
        logger.info('监控服务已通过 MONITOR_ENABLED=0 禁用')
        return False

    if Config.DEBUG and os.environ.get('WERKZEUG_RUN_MAIN') != 'true':
        logger.info('检测到 reloader 父进程，跳过监控启动（由子进程负责）')
        return False

    started = monitor.start_monitoring()
    if started:
        logger.info('订单监控服务已启动')
    else:
        logger.warning('订单监控服务未启动（线程可能已在运行）')
    return started


def install_shutdown_handlers():
    """
    注册优雅退出处理器（Ctrl+C / SIGTERM）。

    ThreadPoolExecutor 的工作线程是非 daemon 线程，解释器退出时会 join 它们；
    监控任务最长要休眠 300 秒，导致按下 Ctrl+C 后进程迟迟不退出。
    这里在收到信号时先停监控并取消排队任务，再起看门狗兜底强制退出。
    """
    try:
        from utils.shutdown import install_graceful_shutdown

        return install_graceful_shutdown(
            timeout=Config.SHUTDOWN_TIMEOUT,
            callbacks=[monitor.stop_monitoring],
        )
    except Exception:
        logger.exception('注册退出处理器失败，Ctrl+C 可能无法正常退出')
        return None


@app.cli.command('init-db')
def init_db_command():
    """flask init-db：手动执行数据库初始化。"""
    if init_database():
        print('数据库初始化成功')
    else:
        print('数据库初始化失败')


@app.cli.command('set-admin')
@click.argument('username')
def set_admin_command(username):
    """
    flask set-admin <username>：把指定用户设为管理员（2026-10-26 多用户数据隔离）。

    管理员能看到全部订单；普通用户只看自己名下。
    **被提升的用户需要重新登录**——角色在登录时写进 session，改库不会让在线会话自动升级。
    """
    from models.user import User
    from utils.access import ROLE_ADMIN

    user = User.get_by_username(username)
    if not user:
        print('用户不存在: %s' % username)
        raise SystemExit(1)

    if User.set_role(user.id, ROLE_ADMIN):
        print('已将 %s 设为管理员（该用户需重新登录后生效）' % username)
    else:
        print('设置失败，请查看日志')
        raise SystemExit(1)


@app.cli.command('import-turnover')
@click.argument('path', required=False)
def import_turnover_command(path):
    """
    flask import-turnover [csv路径]：导入历年每日成交额 CSV（009 市场成交额）。

    默认导入 example/A股每日成交额_1990至今.csv；整体校验通过才写入，幂等可重复执行。
    """
    from models.market_turnover import MarketDailyTurnover

    try:
        summary = MarketDailyTurnover.import_csv(path)
    except ValueError as exc:
        print('导入失败：%s' % exc)
        raise SystemExit(1)
    print('导入完成：%(days)s 个交易日（%(start_date)s ~ %(end_date)s），来源 %(source)s' % summary)


@app.cli.command('sync-turnover')
@click.option('--source', type=click.Choice(['auto', 'eastmoney', 'tencent']), default='auto',
              help='数据源：auto 东财优先失败切腾讯')
@click.option('--full', is_flag=True, default=False,
              help='强制全量同步（默认库非空走增量；建议每月全量校准一次）')
def sync_turnover_command(source, full):
    """flask sync-turnover：同步每日成交额（默认增量，--full 全量；全量腾讯备源带 60 日写入保护）。"""
    from models.market_turnover import MarketDailyTurnover

    try:
        summary = MarketDailyTurnover.sync_from_source(source, full=full)
    except Exception as exc:
        print('同步失败：%s' % exc)
        raise SystemExit(1)
    print('同步完成：数据源 %(source)s，模式 %(mode)s，覆盖 %(days)s 个交易日（%(start_date)s ~ %(end_date)s）' % summary)
    if summary.get('protected_before'):
        print('备源保护：仅更新 %s 及之后的交易日，更早历史未动' % summary['protected_before'])


def prepare_runtime(strict=False, install_signals=True):
    """
    进程开始对外服务前的启动副作用，`python app.py` 与 gunicorn `post_fork` 共用。

    **为什么必须抽出来**：gunicorn 只做 `import app`，`__main__` 块永不执行，
    于是监控线程 / 退出处理器 / 启动自检全被跳过——结果是"服务起来了但半天没有一行日志"。

    :param strict: True 时缺必填配置即抛 RuntimeError（生产）
    :param install_signals: 是否注册 SIGINT/SIGTERM 处理器；
        gunicorn 下必须传 False——它自己接管了信号，重复注册会破坏 graceful timeout
    """
    validate_runtime_settings(strict=strict)

    # 网络调用兜底超时，避免线程挂死导致进程无法退出
    try:
        from utils.shutdown import set_socket_default_timeout

        set_socket_default_timeout(Config.SOCKET_TIMEOUT)
    except Exception:  # pragma: no cover - 兜底，不应阻断启动
        logger.exception('设置 socket 默认超时失败')

    if install_signals:
        install_shutdown_handlers()
    return start_monitoring_on_startup()


if __name__ == '__main__':
    # 生产环境严格校验配置（缺凭据直接拒绝启动）
    prepare_runtime(strict=not Config.DEBUG)

    try:
        app.run(
            debug=Config.DEBUG,
            use_reloader=Config.DEBUG,
            host=Config.HOST,
            port=Config.PORT,
        )
    except KeyboardInterrupt:
        logger.info('已收到中断信号，应用退出')
    finally:
        monitor.stop_monitoring()
