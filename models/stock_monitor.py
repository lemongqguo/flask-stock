"""
监控服务模型（后台轮询线程）。

本轮修复内容（详见 spec/PROGRESS.md）：
- D-02 收件人为空导致邮件必失败：改为读取环境变量并做发送前校验。
- D-03 阈值持续满足时重复告警：引入 AlarmThrottle 冷却机制。
- D-04 非交易时段仍高频轮询：非交易时段降频休眠。
- D-05 重启/reloader 下可能拉起多个线程：加锁 + 存活检查，重复启动直接拒绝。
- D-11 异常被 print 吞掉：统一 logger.exception，删除散落 print。
"""
import concurrent.futures
import logging
import os
import random
import threading
import time

import pysnowball as ball

from config import Config, XueqiuToken
from models.account_settings import (
    UserNotifyPref,
    notify_enabled,
    prefs_for_user,
    recipients_for_user,
    resolve_alarm_recipients,
    resolve_bench_code,
    resolve_bench_for_stock,
    unique_benches_for_stocks,
)
from models.market_turnover import MarketDailyTurnover
from models.stock_master import StockMaster
from models.stock_warehouse import StockWarehouse
from models.stock_pe import StockPe
from models.stock_pb import StockPb
from models.stock_alarm import StockAlarm
from models.stock_indicator import StockBenchKline, StockIndicator, StockIndicatorConfig
from models.stock_kline import StockKline
from models.stock_valuation import (
    StockStrategy,
    StockStrategyConfig,
    StockValuationBackfill,
    StockValuationHistory,
)
from utils.alarm_rules import (
    ALARM_TYPE_INDICATOR,
    ALARM_TYPE_PB,
    ALARM_TYPE_PE,
    ALARM_TYPE_PRICE,
    ALARM_TYPE_SELL,
    ALARM_TYPE_STRATEGY,
    NOTIFY_FAILED,
    NOTIFY_SENT,
    NOTIFY_SKIPPED,
    alarm_key_prefix,
    build_daily_summary,
    build_gear_alarm,
    build_sell_alarm,
    check_sell,
    determine_lower_gear,
    make_alarm_key,
    threshold_of,
)
from utils.alarm_throttle import AlarmThrottle
from utils import quote_fallback
from utils.indicator_rules import (
    DEFAULT_BENCH_CODE,
    DEFAULT_THRESHOLDS,
    SUBTYPE_COMBO,
    SUBTYPE_LOW_DRAWDOWN,
    build_indicator_alarm,
    is_combo_hit,
    is_low_drawdown_hit,
    n_day_return,
)
from utils.strategy_rules import (
    DEFAULT_PARAMS,
    SUBTYPE_COMBO as STRATEGY_SUBTYPE_COMBO,
    build_strategy_alarm,
    is_global_code,
)
from utils.mail_sender import send_mail
from utils.snowball_errors import describe as describe_xueqiu_error
from utils.snowball_errors import parse_xueqiu_error, should_backoff
from utils.trading_time import (
    describe_session,
    is_trading_time,
    is_trading_time_for_stock,
)

logger = logging.getLogger(__name__)


class StockMonitor:
    def __init__(self, config=None):
        self.config = config or Config
        self.is_running = False
        self.monitor_thread = None
        self._stop_event = threading.Event()
        self._start_lock = threading.Lock()
        self._throttle = AlarmThrottle(cooldown_seconds=self.config.ALARM_COOLDOWN_SECONDS)
        # 同一雪球错误码的提示节流：避免 Token 失效时每只股票打一条日志
        self._notice_throttle = AlarmThrottle(
            cooldown_seconds=self.config.XUEQIU_NOTICE_INTERVAL
        )
        # 指标类独立冷却（默认 24h）：52 周回撤 >35% 是持续状态，用价格告警的 4h 会连发数日
        # （测试用的最小配置对象可能不含指标项，故走 getattr 兜底）
        indicator_hours = getattr(self.config, 'IND_COOLDOWN_HOURS', 24)
        self._indicator_throttle = AlarmThrottle(cooldown_seconds=max(0, int(indicator_hours)) * 3600)
        # 选股策略类独立冷却（默认 24h，010）：估值便宜+超跌同样是持续状态，与指标同理走长冷却
        strategy_hours = getattr(self.config, 'VAL_COOLDOWN_HOURS', 24)
        self._strategy_throttle = AlarmThrottle(cooldown_seconds=max(0, int(strategy_hours)) * 3600)
        # 雪球退避：Token 失效/限流期间不再请求，避免无谓消耗与日志刷屏
        self._xueqiu_backoff_until = 0.0
        self._xueqiu_backoff_reason = ''
        # --- 全局速率限制（2026-12-08）---
        # 线程池 MONITOR_MAX_WORKERS 个 worker 并发 fetch，每个 worker 内部 sleep
        # 30~300s 但**彼此独立**——雪球端实际看到的是「每隔 30~300s 来一批 N 个」
        # 而不是「每隔 30~300s 来 1 个」。加一个全局速率锁，所有 worker 共享同一
        # 条节流队列，保证雪球/降级源请求之间至少有 min_delay 间隔，不会被风控。
        self._xueqiu_rate_lock = threading.Lock()
        self._xueqiu_next_fetch_at = 0.0   # monotonic，下一个请求最早可发时间
        self._fallback_rate_lock = threading.Lock()
        self._fallback_next_fetch_at = 0.0

        # 线程池复用并在停止时 shutdown(wait=False, cancel_futures=True)：
        # 非 daemon 工作线程会让进程在 Ctrl+C 后卡在 join 上（见 utils/shutdown.py）
        self._executor = None
        self._executor_lock = threading.Lock()
        # 基准指数日线每交易日只需同步一次：**按基准代码分别记录**日期。
        # 原来只有一个 `_bench_synced_date`，任一市场成功即把全部基准标成"今天已同步"，
        # 同轮失败的恒生/标普当天不再重试，港美股 RS20 整天用陈旧基准。
        self._bench_synced_dates = {}
        # 活跃订单取样：靠 `get_active_stocks` 的「最久未被采集优先」排序实现轮转，
        # 不再维护内存态 offset——内存态在进程重启后会丢，最小 id 会永远排不到
        # （2026-12-09：id=1 的 PE/PB 停留在 12-08，同代码的 id=95 已到 12-09）。
        # 排序状态存在 `stock_master.updated_at` 里，重启不丢。
        # stats 同时被监控主循环、线程池 worker、成交额线程、告警补发线程写入，
        # `dict[key] += 1` 是读-改-写三步，并发会丢计数，统一走这把锁。
        self._stats_lock = threading.Lock()
        # 市场成交额自动同步（009，ADR-008）：下次到点时间（monotonic），0 = 启动后首轮即同步
        self._turnover_next_sync_at = 0.0
        self._turnover_last_at = None   # 最近一次自动同步时间（墙钟，供状态展示）
        self._turnover_last_ok = None   # 最近一次自动同步成败
        # 独立同步线程（2026-11-20）：主循环一轮要 30 分钟以上，挂在那里 5 分钟间隔兑现不了
        self.turnover_thread = None
        # 行情降级链（第四批）：雪球不可用时按 ORDER 尝试东财/腾讯。
        # 降级路径不走雪球的节流 sleep，必须自控频：每股代码最小间隔 + 按源退避
        self._fallback_lock = threading.Lock()
        self._fallback_last_at = {}    # stock_code -> 上次请求（monotonic）
        self._fallback_backoff = {}    # source -> 退避截止（monotonic）
        # 告警邮件失败补发（P1-2）：下次扫描时间（monotonic），0 = 启动后首轮即扫描
        self._alarm_retry_next_at = 0.0
        self._alarm_retry_last = None   # 最近一轮补发结果（墙钟 + 计数，供状态展示）
        # 生效基准指数（账户设置 > IND_BENCH > 沪深300）：_check_indicators 每只股票都会问一次，
        # 直接打库会放大成 N 次查询，故缓存 60 秒（改设置后一分钟内生效）
        self._bench_code_cache = None
        self._bench_code_cached_at = 0.0
        # 每日汇总邮件：每个自然日只发一次
        self._daily_summary_date = None
        # 同一轮内按股票代码共享外部结果（2026-10-26 方案 A）：
        # 同一只票被多个用户各持有一条时，不应对雪球重复请求
        self._round_lock = threading.Lock()
        self._round_cache = {'quote': {}, 'kline': {}}
        self._round_pending = {}
        self.stats = {
            'rounds': 0,
            'checks': 0,
            'alarms': 0,
            'errors': 0,
            'last_round_at': None,
            'daily_summary': None,
            'alarm_retry': None,
            'quote_fallback': 0,
        }

    def _bump_stat(self, key, delta=1):
        """线程安全地累加统计计数（主循环 + worker 线程并发写）。"""
        with self._stats_lock:
            self.stats[key] = self.stats.get(key, 0) + delta

    # ------------------------------------------------------------------
    # 雪球退避
    # ------------------------------------------------------------------
    def _xueqiu_backoff_remaining(self):
        """退避剩余秒数，0 表示未退避。"""
        return max(0.0, self._xueqiu_backoff_until - time.time())

    @property
    def xueqiu_backoff_remaining(self):
        return self._xueqiu_backoff_remaining()

    def _enter_xueqiu_backoff(self, reason):
        seconds = max(0, self.config.XUEQIU_BACKOFF_SECONDS)
        if seconds <= 0 or self._xueqiu_backoff_remaining() > 0:
            return
        self._xueqiu_backoff_until = time.time() + seconds
        self._xueqiu_backoff_reason = reason
        logger.warning('%s；已暂停请求雪球 %s 秒（可用 XUEQIU_BACKOFF_SECONDS 调整）', reason, seconds)

    def _handle_xueqiu_error(self, stock_code, exc):
        """
        处理雪球接口错误：业务错误只提示，不打堆栈；未知错误才记 exception。

        :return: True 表示已识别为业务错误（调用方无需额外处理）
        """
        code, description = parse_xueqiu_error(exc)
        if code is None:
            logger.exception('获取行情失败（未知异常）stock=%s', stock_code)
            return False

        if should_backoff(code):
            self._enter_xueqiu_backoff(describe_xueqiu_error(code, description))
            return True

        # 非退避类业务错误（如代码不存在）：按错误码节流提示
        if self._notice_throttle.should_fire(f'xueqiu:{code}'):
            logger.warning(
                '%s stock=%s', describe_xueqiu_error(code, description), stock_code
            )
        return True

    # ------------------------------------------------------------------
    # 线程生命周期
    # ------------------------------------------------------------------
    def start_monitoring(self):
        """
        启动监控线程。已运行时直接返回 False，保证全局只有一个监控线程（D-05）。
        """
        with self._start_lock:
            if self.monitor_thread and self.monitor_thread.is_alive():
                logger.warning('监控线程已在运行（pid=%s），忽略重复启动请求', os.getpid())
                return False

            self._stop_event.clear()
            self.is_running = True
            self.monitor_thread = threading.Thread(
                target=self.monitor_loop, name='stock-monitor', daemon=True
            )
            self.monitor_thread.start()
            # 成交额同步独立成线程：与行情采集解耦，才能按配置的间隔准时执行
            if getattr(self.config, 'TURNOVER_AUTO_SYNC_ENABLED', True):
                self.turnover_thread = threading.Thread(
                    target=self._turnover_sync_loop, name='turnover-sync', daemon=True
                )
                self.turnover_thread.start()
            logger.info('股票监控已启动 pid=%s thread=%s', os.getpid(), self.monitor_thread.name)
            return True

    def stop_monitoring(self, join_timeout=5):
        """
        停止监控线程并释放线程池。

        :param join_timeout: 等待监控线程退出的秒数；超时不阻塞调用方
        """
        with self._start_lock:
            if not self.is_running:
                self.shutdown_executor()
                return False
            self.is_running = False
            self._stop_event.set()

        # 先取消尚未开始的任务，让工作线程尽快退出
        self.shutdown_executor()

        thread = self.monitor_thread
        if thread and thread.is_alive():
            thread.join(timeout=join_timeout)
            if thread.is_alive():
                logger.warning('监控线程 %s 秒内未退出，将由退出看门狗处理', join_timeout)

        turnover = self.turnover_thread
        if turnover and turnover.is_alive():
            turnover.join(timeout=join_timeout)
            if turnover.is_alive():
                logger.warning('成交额同步线程 %s 秒内未退出，将由退出看门狗处理', join_timeout)
        logger.info('股票监控已停止')
        return True

    # ------------------------------------------------------------------
    # 线程池
    # ------------------------------------------------------------------
    def _get_executor(self):
        """懒创建线程池（重启监控后可复用新的池）。"""
        with self._executor_lock:
            if self._executor is None:
                self._executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=self.config.MONITOR_MAX_WORKERS,
                    thread_name_prefix='monitor-worker',
                )
            return self._executor

    def shutdown_executor(self, wait=False):
        """
        关闭线程池并取消排队任务。

        ``cancel_futures=True`` 只丢弃**尚未开始**的任务；已经在跑的任务仍要自己返回，
        所以非 daemon 工作线程未必立刻消失（这也是为什么还需要 ``utils/shutdown`` 的看门狗）。
        真正让运行中任务快速返回的是两件事：
        - 休眠走 ``_stop_event.wait()``，收到停止信号立即返回；
        - 网络调用受 ``SOCKET_TIMEOUT`` 兜底，不会永久挂起。
        """
        with self._executor_lock:
            executor, self._executor = self._executor, None

        if executor is None:
            return False
        try:
            executor.shutdown(wait=wait, cancel_futures=True)
        except TypeError:  # Python < 3.9 不支持 cancel_futures
            executor.shutdown(wait=wait)
        return True

    def get_status(self):
        """返回监控运行状态，供页面展示与排障。"""
        return {
            'running': self.is_running,
            'thread_alive': bool(self.monitor_thread and self.monitor_thread.is_alive()),
            'in_trading_hours': is_trading_time(),
            'session': describe_session(),
            'cooldown_seconds': self.config.ALARM_COOLDOWN_SECONDS,
            'indicator_cooldown_seconds': self._indicator_throttle.cooldown_seconds,
            # 与发信同源：页面/接口看到的收件人数就是真正会收到邮件的人数
            'recipients': len(resolve_alarm_recipients()['recipients']),
            'xueqiu_backoff_remaining': int(self._xueqiu_backoff_remaining()),
            'xueqiu_backoff_reason': self._xueqiu_backoff_reason,
            'turnover_last_sync_at': self._turnover_last_at,
            'turnover_last_sync_ok': self._turnover_last_ok,
            'alarm_retry_last': self._alarm_retry_last,
            'stats': dict(self.stats),
        }

    def _sleep(self, seconds):
        """可被停止信号打断的休眠。返回 True 表示收到了停止信号。"""
        if seconds <= 0:
            return self._stop_event.is_set()
        return self._stop_event.wait(seconds)

    # ------------------------------------------------------------------
    # 数据获取
    # ------------------------------------------------------------------
    def _fetch_delay_range(self, stock_code=None):
        """
        本轮某只标的拉取前的节流区间（秒）。

        按股票所属市场的交易时段判定：
          - A股 SH/SZ → 09:30-11:30 + 13:00-15:00
          - 港股 5位数字 → 09:30-12:00 + 13:00-16:00
          - 美股 纯字母/.USOF → 21:30-04:00 BJ（夏令时 20:30-03:00）
        各市场在自己的活跃时段用紧节流（8~15s），非活跃时段松节流（60~300s）。
        """
        if stock_code and is_trading_time_for_stock(stock_code):
            return self.config.FETCH_MIN_DELAY, self.config.FETCH_MAX_DELAY
        return (self.config.MONITOR_OFF_HOURS_FETCH_MIN_DELAY,
                self.config.MONITOR_OFF_HOURS_FETCH_MAX_DELAY)

    def _global_throttle(self, rate_lock, next_fetch_attr, low, high):
        """
        全局速率限制：多线程共享同一节流队列。

        为什么必须全局——线程池 MONITOR_MAX_WORKERS 个 worker 并发 fetch，之前每个
        worker 自己 sleep 30~300s（per-thread 节流），但它们几乎同时起跑，雪球端
        实际看到的是「每隔 30~300s 来一批 N 个」——完全达不到限频效果。

        语义：所有 worker 在 rate_lock 上排队。拿到锁的线程：
          1. 看 next_fetch_at，如果还没到就 sleep 到那个时间
          2. 把 next_fetch_at 推进 random.uniform(low, high) 秒
          3. 释放锁，去发请求

        这样雪球端看到的就是「每隔 low~high 秒来 1 个」，达到真正的串行限频。

        :param rate_lock:   threading.Lock()，所有同类型请求共享
        :param next_fetch_attr: 字符串，self 上存"下一个请求可发时间"的属性名
        :param low/high:    节流区间（秒）
        :return: True=正常放行；False=休眠期间收到停止信号，应尽快退出
        """
        low = max(0.0, float(low))
        high = max(low, float(high))
        with rate_lock:
            now = time.monotonic()
            next_at = getattr(self, next_fetch_attr, 0.0)
            wait = max(0.0, next_at - now)
            # 关键：my_next 必须从"自己真正放行的时间点"（now + wait）往后推，
            # 而不是从"现在读锁的时间点"（now）。否则排队中的线程会被过早放行，
            # 前一个还没 sleep 完，后一个已经抢到"下一次"的时间戳了——等于节流失效。
            my_release_at = now + wait
            my_next = my_release_at + random.uniform(low, high)
            setattr(self, next_fetch_attr, my_next)

        if wait > 0:
            if self._sleep(wait):   # 锁外 sleep，让后续线程排队
                return False
        return True

    def _reset_round_cache(self):
        """
        每轮开始时清空共享结果。

        **必须每轮清**：缓存的是实时行情与当日 K 线，跨轮复用会让我们拿昨天的价格去判告警。
        """
        with self._round_lock:
            self._round_cache = {'quote': {}, 'kline': {}}
            self._round_pending = {}

    def _shared_result(self, kind, stock_code, producer):
        """
        本轮内按股票代码共享外部结果：同一代码的并发任务只有第一个真正去请求，
        其余等待并复用。

        为什么必须有：2026-10-26 起同一代码可被多个用户各持有一条，
        不共享就会对同一个代码打出 N 次雪球请求，外部请求量随用户数线性增长。

        :param kind: 'quote'（行情快照）或 'kline'（日线）
        :param producer: 真正发起外部请求的 Callable
        :return: 结果；失败返回 None。**失败不缓存**——否则一次超时会连坐同代码的其他订单
        """
        key = (kind, stock_code)

        with self._round_lock:
            cached = self._round_cache.get(kind) or {}
            if stock_code in cached:
                return cached[stock_code]
            waiter = self._round_pending.get(key)
            if waiter is None:
                self._round_pending[key] = waiter = threading.Event()
                owner = True
            else:
                owner = False

        if not owner:
            # 首个请求者还在节流/网络等待里，等它拿回来复用即可（比重复请求省一次调用）。
            # 等待必须有上限：首请求者若因网络/数据库卡死迟迟不返回，
            # 同伴会永久挂在这个 Event 上（线程池被慢慢占满，整轮再也无法推进）。
            timeout = getattr(self.config, 'MONITOR_SHARED_WAIT_TIMEOUT', 900) or 900
            if not waiter.wait(float(timeout)):
                logger.warning(
                    '等待同代码共享结果超时（%ss），本轮放弃 kind=%s stock=%s',
                    timeout, kind, stock_code,
                )
                return None
            with self._round_lock:
                return (self._round_cache.get(kind) or {}).get(stock_code)

        try:
            value = producer()
            if value is not None:
                # 必须先发布结果再放行等待者；否则等待者可能读到空缓存并跳过自己的回写。
                with self._round_lock:
                    self._round_cache.setdefault(kind, {})[stock_code] = value
            return value
        finally:
            # 无论成败都要放行等待者，否则一次异常会把同伴永久挂住。
            with self._round_lock:
                self._round_pending.pop(key, None)
            waiter.set()

    def get_stock_data(self, stock_code):
        """
        从雪球获取单只股票的行情快照。

        注意：stock_code 需带交易所前缀，例如 SZ002027、SH600000。

        :return: 包含 current/pe_ttm/pb/dividend_yield/name 的 dict，失败返回 None
        """
        token = XueqiuToken.TOKEN
        if not token:
            if self._notice_throttle.should_fire('xueqiu:no-token'):
                logger.warning('未配置雪球 Token（环境变量 XUEQIU_TOKEN），降级到备用行情源')
            return self._fetch_quote_fallback(stock_code)

        # Token 失效/限流退避期内不再请求，避免无效调用刷屏（改走降级源）
        if self._xueqiu_backoff_remaining() > 0:
            return self._fetch_quote_fallback(stock_code)

        try:
            # 全局节流：所有 worker 共享同一条排队队列，保证雪球请求之间至少 low 秒间隔。
            # 之前每个 worker 自己 sleep 30~300s 但彼此独立 → 雪球端每 30~300s 来一批 N 个。
            low, high = self._fetch_delay_range(stock_code)
            if not self._global_throttle(
                    self._xueqiu_rate_lock, '_xueqiu_next_fetch_at', low, high):
                return None

            ball.set_token(token)
            data = ball.quote_detail(stock_code)

            if not isinstance(data, dict) or 'data' not in data or 'quote' not in data['data']:
                logger.warning('雪球返回数据格式异常 stock=%s，降级到备用行情源', stock_code)
                return self._fetch_quote_fallback(stock_code)

            quote = data['data']['quote']
            stock_data = {
                'current': quote.get('current'),
                'pe_ttm': quote.get('pe_ttm'),
                'pb': quote.get('pb'),
                'dividend_yield': quote.get('dividend_yield'),
                'name': quote.get('name'),
                # 52 周高低：雪球直接提供，不自行计算 52 周窗口（006 指标监控）
                'high52w': quote.get('high52w', quote.get('high52_week')),
                'low52w': quote.get('low52w', quote.get('low52_week')),
            }
            # 每真正取回一次行情就打一条，便于在终端直接看到"在拉、拉到了什么"。
            # 只在这里打：同一代码本轮由 _shared_result 保证只请求一次，不会重复刷屏。
            logger.info(
                '雪球行情 name=%s stockid=%s current=%s pe=%s pb=%s 股息=%s 52W低=%s 52W高=%s',
                stock_data['name'],
                stock_code,
                stock_data['current'],
                stock_data['pe_ttm'],
                stock_data['pb'],
                stock_data['dividend_yield'],
                stock_data['low52w'],
                stock_data['high52w'],
            )
            return stock_data
        except Exception as exc:
            self._handle_xueqiu_error(stock_code, exc)
            return self._fetch_quote_fallback(stock_code)

    def _fetch_quote_fallback(self, stock_code):
        """
        雪球不可用时的行情降级（第四批）：按 `QUOTE_FALLBACK_ORDER` 依次尝试备用源。

        背景：Token 失效 / 限流 / 未配置时雪球路径直接返回 None，价格 / PE / PB /
        指标告警判定整体停摆；东财 / 腾讯的公开快照不需要 Token，可接续监控。

        限速两条（降级路径不走雪球的节流 sleep，必须自己控频）：
        - **每股代码** `QUOTE_FALLBACK_MIN_INTERVAL` 秒内不重复请求——交易时段轮间隔
          为 0，同一代码又可能被多个订单共享，这是唯一的一道闸；
        - **按源退避** `QUOTE_FALLBACK_BACKOFF_SECONDS` 秒——只对网络异常退避。
          解析不到数据（代码不存在 / 字段缺失）**不**退避：否则一只坏代码
          就能把整个源关掉 5 分钟，连坐其他正常标的。

        :return: 与雪球路径同构的 dict；全部源不可用返回 None
        """
        if not getattr(self.config, 'QUOTE_FALLBACK_ENABLED', True):
            return None

        # config.py 已强制 [1, 300]，这里再 clamp 一次防运行时有人反射改 config
        min_interval_raw = float(getattr(self.config, 'QUOTE_FALLBACK_MIN_INTERVAL', 30) or 30)
        min_interval = max(1.0, min(300.0, min_interval_raw))

        # 全局速率限制：所有代码排队，防止并发 worker 同时冲出去打爆降级源
        if not self._global_throttle(
                self._fallback_rate_lock, '_fallback_next_fetch_at',
                min_interval, min_interval * 1.5):   # 轻微抖动避免固定节奏
            return None

        now = time.monotonic()
        with self._fallback_lock:
            last = self._fallback_last_at.get(stock_code, 0.0)
            if min_interval > 0 and now - last < min_interval:
                return None
            # 先置位再请求：失败也占位，防止并发订单对同一代码连打
            self._fallback_last_at[stock_code] = now

        try:
            backoff_seconds = max(0, int(getattr(self.config, 'QUOTE_FALLBACK_BACKOFF_SECONDS', 300) or 300))
        except (TypeError, ValueError):
            backoff_seconds = 300
        order = [part.strip().lower() for part in
                 str(getattr(self.config, 'QUOTE_FALLBACK_ORDER', 'tencent,eastmoney') or '').split(',')
                 if part.strip()]

        for source in order:
            if source not in quote_fallback.SOURCES:
                logger.warning('忽略未知降级行情源：%r', source)
                continue
            with self._fallback_lock:
                until = self._fallback_backoff.get(source, 0.0)
            if now < until:
                continue
            try:
                data = quote_fallback.fetch_quote(source, stock_code)
            except Exception:
                # 网络异常：按源退避，换个源继续（不放弃本轮）
                with self._fallback_lock:
                    self._fallback_backoff[source] = time.monotonic() + backoff_seconds
                self._bump_stat('errors')
                logger.exception('降级行情源 %s 请求失败，退避 %ss stock=%s',
                                 source, backoff_seconds, stock_code)
                continue
            if not data:
                continue
            self._bump_stat('quote_fallback')
            logger.info(
                '降级行情[%s] name=%s stockid=%s current=%s pe=%s pb=%s 52W低=%s 52W高=%s',
                quote_fallback.SOURCE_LABELS.get(source, source),
                data.get('name'), stock_code, data.get('current'),
                data.get('pe_ttm'), data.get('pb'), data.get('low52w'), data.get('high52w'),
            )
            return data
        return None

    # ------------------------------------------------------------------
    # 告警
    # ------------------------------------------------------------------
    def _send_alert_mail_status(self, subject, body, alarm_type=None, owner_user_id=None):
        """
        发送告警邮件并返回通知状态。

        跳过（skipped）的三种情形，都明确记日志而非静默失败：
        - 该类告警的通知开关被关掉（账户设置 → 告警通知；告警**仍然落库**，只是不发信）；
        - 邮件总开关 `ALARM_MAIL_ENABLED=0`；
        - 解析不到收件人（归属人邮箱为空且环境变量也未设置）。
        发送抛异常时记日志并返回 failed，不向上抛，避免打断监控主循环。

        :param alarm_type: 告警类型（ALARM_TYPE_*）；为 None 表示不受分类开关约束（如每日汇总）
        :param owner_user_id: **订单归属人** id（2026-10-26 多用户数据隔离）：
                              谁的票告警就按谁的开关与邮箱发。为 None（如每日汇总、
                              老数据无归属）时沿用旧的全局口径
        :return: NOTIFY_SENT / NOTIFY_FAILED / NOTIFY_SKIPPED
        """
        if alarm_type is not None and not notify_enabled(alarm_type, prefs_for_user(owner_user_id)):
            logger.info('通知偏好已关闭该类告警邮件（%s），跳过: %s', alarm_type, subject)
            return NOTIFY_SKIPPED

        if not self.config.ALARM_MAIL_ENABLED:
            logger.info('邮件告警已关闭（ALARM_MAIL_ENABLED=0），跳过: %s', subject)
            return NOTIFY_SKIPPED

        recipients = recipients_for_user(owner_user_id)['recipients']
        if not recipients:
            logger.warning('未解析到告警收件人（ALARM_RECIPIENTS 为空且账户邮箱未设置），'
                           '跳过邮件发送: %s', subject)
            return NOTIFY_SKIPPED

        try:
            sent = send_mail(subject=subject, body=body, recipients=recipients)
        except Exception:
            logger.exception('告警邮件发送异常: %s', subject)
            return NOTIFY_FAILED
        return NOTIFY_SENT if sent else NOTIFY_FAILED

    def _send_alert_mail(self, subject, body):
        """发送告警邮件；True 表示已发出（保留布尔语义）。"""
        return self._send_alert_mail_status(subject, body) == NOTIFY_SENT

    def _emit_alarm(self, stock, alarm_key, subject, body,
                    alarm_type=None, alarm_subtype=None, alarm_level=None,
                    throttle=None):
        """
        产生一条告警：冷却检查 -> 落库 -> 发邮件 -> 回写通知状态。

        :param alarm_key: 由 alarm_rules.make_alarm_key 生成的冷却 key
        :param alarm_type: 告警类型（sell/price/pe/pb/indicator），供告警历史按类型筛选
        :param alarm_subtype: 指标类子类型
        :param alarm_level: 档位 1/2/3
        :param throttle: 冷却器，缺省用 `self._throttle`（4h）。
                         指标类传入 `self._indicator_throttle`（24h），与价格/估值互不干扰
        :return: True 表示本次真正产生了告警
        """
        key = alarm_key
        throttle = throttle or self._throttle
        if not throttle.should_fire(key):
            logger.debug('告警处于冷却期，跳过 stock=%s key=%s', stock.stock_code, key)
            return False

        self._bump_stat('alarms')
        logger.info('触发告警 [%s] %s', key, body)
        alarm_id = StockAlarm.create(
            stock.id, body,
            alarm_type=alarm_type,
            alarm_subtype=alarm_subtype,
            alarm_level=alarm_level,
        )
        # 告警邮件按**订单归属人**发（多用户数据隔离）；
        # 归属缺失（存量数据）时 getattr 返回 None，自动回退到旧的全局口径
        status = self._send_alert_mail_status(
            subject, body, alarm_type=alarm_type,
            owner_user_id=getattr(stock, 'user_id', None),
        )
        StockAlarm.update_notify_status(alarm_id, status)
        return True

    def _check_price_alarms(self, stock, warehouse, current):
        """价格类告警：卖出价 + 三档建仓价。"""
        stock_name = stock.stock_name

        # 卖出告警
        if check_sell(current, getattr(warehouse, 'sell_rate', None)):
            subject, body = build_sell_alarm(stock_name, current, warehouse.sell_rate)
            self._emit_alarm(
                stock, alarm_key_prefix(stock.id, ALARM_TYPE_SELL), subject, body,
                alarm_type=ALARM_TYPE_SELL,
            )
        else:
            self._throttle.clear(alarm_key_prefix(stock.id, ALARM_TYPE_SELL))

        # 三档建仓价
        gear = determine_lower_gear(
            current,
            getattr(warehouse, 'stock_valueone', None),
            getattr(warehouse, 'stock_valuetwo', None),
            getattr(warehouse, 'stock_valuethree', None),
        )
        if gear is None:
            self._throttle.clear_prefix(alarm_key_prefix(stock.id, ALARM_TYPE_PRICE) + ':')
            return

        threshold = threshold_of(
            gear,
            warehouse.stock_valueone,
            warehouse.stock_valuetwo,
            warehouse.stock_valuethree,
        )
        subject, body = build_gear_alarm(
            stock_name, ALARM_TYPE_PRICE, gear, current, threshold
        )
        self._emit_alarm(
            stock, make_alarm_key(stock.id, ALARM_TYPE_PRICE, gear), subject, body,
            alarm_type=ALARM_TYPE_PRICE, alarm_level=gear,
        )

    # ------------------------------------------------------------------
    # 指标监控（006）
    # ------------------------------------------------------------------
    def _indicator_defaults(self):
        """
        把配置里的全局 `IND_*` 阈值取出来；缺少某项时用 `DEFAULT_THRESHOLDS` 兜底。

        刻意不用 `self.config.X` 直取：测试与其他调用方可能传入最小配置对象。
        """
        return {
            'low52w_near_pct': getattr(self.config, 'IND_LOW52W_NEAR_PCT',
                                       DEFAULT_THRESHOLDS['low52w_near_pct']),
            'drawdown_52w_pct': getattr(self.config, 'IND_DRAWDOWN_52W_PCT',
                                        DEFAULT_THRESHOLDS['drawdown_52w_pct']),
            'rs20_pct': getattr(self.config, 'IND_RS20_PCT', DEFAULT_THRESHOLDS['rs20_pct']),
            'rs5_ratio': getattr(self.config, 'IND_RS5_RATIO', DEFAULT_THRESHOLDS['rs5_ratio']),
            'rs5_min_drop_pct': getattr(self.config, 'IND_RS5_MIN_DROP_PCT',
                                        DEFAULT_THRESHOLDS['rs5_min_drop_pct']),
            'rs5_min_bench_drop_pct': getattr(self.config, 'IND_RS5_MIN_BENCH_DROP_PCT',
                                              DEFAULT_THRESHOLDS['rs5_min_bench_drop_pct']),
        }

    def _current_bench_code(self, stock_code=None):
        """
        生效基准指数：按股票代码前缀返回对应市场的指数。

        - 传 stock_code（如 SH600000 / HK00700）→ 走 per-stock 映射：
          SH/SZ → 沪深300，HK → 恒生，美股/未知 → 标普500；
        - 不传 → 回退账户默认基准（兼容旧调用点与 `_maybe_sync_bench`）。

        不缓存 per-stock 结果（映射是纯函数，查一次 dict 而已）；
        账户默认基准仍保留 60 秒缓存（避免每只股票放大账户查询）。
        """
        if stock_code:
            return resolve_bench_for_stock(stock_code)
        now = time.time()
        if self._bench_code_cache and now - self._bench_code_cached_at < 60:
            return self._bench_code_cache
        code = resolve_bench_code(getattr(self.config, 'IND_BENCH', DEFAULT_BENCH_CODE))
        self._bench_code_cache = code
        self._bench_code_cached_at = now
        return code

    def _maybe_send_daily_summary(self):
        """
        每日汇总邮件：开关打开 + 已到发送时间 + 近 24 小时有告警，才发，且**每天只发一次**。

        设计要点：
        - 无告警不发空邮件（空邮件比不发更烦人），且不把当天标记为已发——收盘前出现告警仍会补发；
        - 成败都记当天：发送失败不重试，否则 SMTP 一挂就是每轮一封；
        - 汇总窗口固定 24 小时，时间点由 `DAILY_SUMMARY_TIME` 控制（默认 08:30）。
        """
        prefs = UserNotifyPref.effective()
        if not prefs.get('notify_daily'):
            return False

        send_at = getattr(self.config, 'DAILY_SUMMARY_TIME', '08:30') or '08:30'
        if time.strftime('%H:%M') < send_at:
            return False

        today = time.strftime('%Y-%m-%d')
        if self._daily_summary_date == today:
            return False

        summary = StockAlarm.summarize_since(24)
        if not summary or not summary.get('total'):
            logger.info('近 24 小时无告警，跳过每日汇总邮件')
            return False

        try:
            subject, body = build_daily_summary(summary)
        except Exception:
            self._bump_stat('errors')
            logger.exception('构造每日汇总邮件失败')
            return False

        status = self._send_alert_mail_status(subject, body)
        self._daily_summary_date = today
        self.stats['daily_summary'] = status
        logger.info('每日汇总邮件状态=%s（近 24h 共 %s 条告警）',
                    status, summary.get('total'))
        return status == NOTIFY_SENT

    def _maybe_sync_bench(self, stock_codes=None):
        """
        同步所有**按市场映射得出**的基准指数日线：每个交易日一次。

        - stock_codes=None → 回退只同步账户默认基准（兼容无人持有时的兜底）；
        - 传入 → 先去重得到需同步的基准集合（沪深300/恒生/标普按需），逐个同步。

        同步失败不抛异常——只会导致本轮对应市场的 rs20 / strategy S2 因缺基准
        数据而不参与判定。
        """
        if self._xueqiu_backoff_remaining() > 0:
            return False

        if stock_codes:
            benches = unique_benches_for_stocks(stock_codes)
        else:
            benches = {self._current_bench_code()}

        today = time.strftime('%Y-%m-%d')
        synced_any = False
        for bench_code in benches:
            try:
                has_data = StockBenchKline.get_latest_trade_date(bench_code) is not None
            except Exception:
                self._bump_stat('errors')
                logger.exception('查询基准日线最新交易日失败 bench=%s', bench_code)
                continue
            # 每个基准单独记账：A 股基准同步成功不能掩盖恒生/标普当轮的失败。
            # 没有历史数据时也不能跳过——今天刚接入的基准必须先拉到第一份数据。
            if has_data and self._bench_synced_dates.get(bench_code) == today:
                continue
            try:
                saved = StockBenchKline.sync_from_snowball(bench_code)
            except Exception:
                self._bump_stat('errors')
                logger.exception('同步基准日线失败 bench=%s', bench_code)
                continue
            if saved > 0:
                synced_any = True
                self._bench_synced_dates[bench_code] = today

        return synced_any

    def _maybe_sync_turnover(self):
        """
        市场成交额自动同步（009，ADR-008）：每 TURNOVER_AUTO_SYNC_INTERVAL 秒一次（默认 3h）。

        - 走增量路径（库非空只取最近约 60 个交易日）；**空库跳过**——避免无人值守时
          腾讯备源全量写入造成口径污染（历史全量应 CSV 导入或手动同步）；
        - **失败也计入间隔**：交易时段轮间隔为 0，失败若下轮重试等于每几秒打一次挂掉的源；
        - 与雪球无关（东财/腾讯源），由独立线程 `_turnover_sync_loop` 驱动，不受行情节流影响。
        """
        if not getattr(self.config, 'TURNOVER_AUTO_SYNC_ENABLED', True):
            return False
        try:
            interval = max(60, int(getattr(self.config, 'TURNOVER_AUTO_SYNC_INTERVAL', 10800) or 10800))
        except (TypeError, ValueError):
            interval = 10800  # 非法配置形态回落默认，确保先置位再执行（防每轮报错风暴）
        now = time.monotonic()
        if now < self._turnover_next_sync_at:
            return False
        self._turnover_next_sync_at = now + interval  # 到点即置位，成败都计间隔（防重试风暴）
        try:
            if MarketDailyTurnover.count() == 0:
                logger.info('成交额库为空，跳过自动同步（请先导入历史 CSV 或手动点「同步数据」）')
                return False
            summary = MarketDailyTurnover.sync_from_source('auto')
        except Exception:
            self._bump_stat('errors')
            self._turnover_last_ok = False
            logger.exception('市场成交额自动同步失败')
            return False
        self._turnover_last_at = time.strftime('%Y-%m-%d %H:%M:%S')
        self._turnover_last_ok = True
        logger.info('市场成交额自动同步完成：%s', summary)
        return True

    def _turnover_sync_loop(self):
        """
        市场成交额独立同步线程（009，2026-11-20 从 monitor_loop 解耦）。

        为什么独立：主循环一轮要处理全部活跃订单，每只拉取前有 30~300s 节流，
        一轮本身就要 30 分钟以上（82 只 / 6 线程实测 35~43 分钟），挂在里面的
        TURNOVER_AUTO_SYNC_INTERVAL=300 永远兑现不了。成交额走东财/腾讯、与雪球无关，
        单开线程后才能按配置间隔执行。

        每轮只睡到「下次到点时间」，并封顶 60s：停止信号随时可打断，也便于配置变更生效。
        """
        logger.info('成交额自动同步线程启动')
        while not self._stop_event.is_set():
            try:
                self._maybe_sync_turnover()
            except Exception:
                self._bump_stat('errors')
                logger.exception('市场成交额自动同步处理失败')
            remaining = self._turnover_next_sync_at - time.monotonic()
            if self._stop_event.wait(max(1.0, min(remaining, 60.0))):
                break
        logger.info('成交额自动同步线程退出')

    def _maybe_retry_alarm_mails(self):
        """
        告警邮件失败补发（P1-2）：把 pending / failed 的告警按归属人重发。

        背景：告警的状态是「落库 → 发信 → 回写」一次定生死，SMTP 抖一次
        （网络波动 / 限流 / 邮件端临时 4xx）这封告警就永久停在 failed，
        用户再也收不到——价格告警的价值全在时效，事后不会有人去翻历史记录。

        设计要点：
        - 每 ALARM_RETRY_INTERVAL 秒扫一轮（默认 30 分钟），**成败都计间隔**
          （与成交额同步一致：SMTP 挂掉时若每轮重试会打成日志与连接风暴）；
        - 只补 pending / failed，**skipped 不补**（那是"故意不发"，见 list_unsent）；
        - 邮件总开关关闭时整轮跳过、**不碰任何行**——否则回写会把 failed
          改成 skipped，重新打开开关也补不回来了；
        - 补发走与首发相同的 _send_alert_mail_status，按订单归属人的开关与
          邮箱发；拿到 skipped 也不回写，等设置就绪后的下一轮自然补上；
        - 单轮最多 ALARM_RETRY_BATCH 条、窗口 ALARM_RETRY_WINDOW_HOURS 小时，
          补发主题带【补发】前缀与原始告警时间，避免与首发混淆。
        """
        if not getattr(self.config, 'ALARM_RETRY_ENABLED', True):
            return False
        if not getattr(self.config, 'ALARM_MAIL_ENABLED', True):
            # 总开关关闭：连行都不查，保持 failed/pending 原样
            return False
        try:
            interval = max(60, int(getattr(self.config, 'ALARM_RETRY_INTERVAL', 1800) or 1800))
        except (TypeError, ValueError):
            interval = 1800  # 非法配置形态回落默认，确保先置位再执行（防每轮报错风暴）
        now = time.monotonic()
        if now < self._alarm_retry_next_at:
            return False
        self._alarm_retry_next_at = now + interval  # 到点即置位，成败都计间隔（防重试风暴）

        hours = getattr(self.config, 'ALARM_RETRY_WINDOW_HOURS', 24)
        batch = getattr(self.config, 'ALARM_RETRY_BATCH', 20)
        try:
            rows = StockAlarm.list_unsent(hours=hours, limit=batch)
        except Exception:
            self._bump_stat('errors')
            logger.exception('查询待补发告警失败')
            return False
        if not rows:
            return False

        sent = failed = skipped = 0
        for row in rows:
            if self._stop_event.is_set():
                break
            alarm_id = row.get('id')
            stock_name = row.get('stock_name') or row.get('stock_code') or '未知标的'
            alarm_time = row.get('alarm_time')
            time_text = (alarm_time.strftime('%Y-%m-%d %H:%M')
                         if hasattr(alarm_time, 'strftime') else str(alarm_time or ''))
            subject = f'【补发】{stock_name} 告警（{time_text}）'
            body = (row.get('alarm_text') or '') + f'\n\n（本邮件为失败补发，原始告警时间 {time_text}）'
            try:
                status = self._send_alert_mail_status(
                    subject, body,
                    alarm_type=row.get('alarm_type'),
                    owner_user_id=row.get('user_id'),
                )
            except Exception:
                self._bump_stat('errors')
                logger.exception('补发告警邮件异常 id=%s', alarm_id)
                continue
            if status == NOTIFY_SENT:
                StockAlarm.update_notify_status(alarm_id, NOTIFY_SENT)
                sent += 1
            elif status == NOTIFY_FAILED:
                # 保持 failed，等下一轮（间隔已置位，不会立刻重试）
                failed += 1
            else:
                # skipped：开关/收件人仍未就绪，**不回写**，保留 pending/failed 原状
                skipped += 1

        self._alarm_retry_last = {
            'at': time.strftime('%Y-%m-%d %H:%M:%S'),
            'scanned': len(rows), 'sent': sent, 'failed': failed, 'skipped': skipped,
        }
        self.stats['alarm_retry'] = dict(self._alarm_retry_last)
        logger.info('告警邮件补发一轮：待补 %s，补成 %s，仍失败 %s，跳过 %s',
                    len(rows), sent, failed, skipped)
        return sent > 0

    def _check_indicators(self, stock, stock_data):
        """
        采集指标 → 幂等落库 → 命中告警。

        约定：
        - 取数失败（K 线不足 / 基准未采集）时对应指标 **不参与判定**，不报错不误报；
        - 新股不足 20 个交易日时 `ret_20d` 为 None → 20 日 / 5 日相关均线指标自动跳过；
        - 两条告警口径（2026-11-02 起）：
          ① `combo`：四条同时成立（`is_combo_hit`）；
          ② `low_drawdown`：52 周新低 + 52 周回撤 同时成立（`is_low_drawdown_hit`）；
          单条命中不告警——四条各自命中率都很高，单条件筛选不符合策略；
          四项全中时只发 `combo` 一条（信息已覆盖 `low_drawdown`，避免同轮两封邮件）；
          未命中的口径会清掉自己的冷却，条件消失后再出现仍能重新告警；
        - 单只标的异常不影响整轮循环。
        """
        if not getattr(self.config, 'IND_ENABLED', True):
            return

        price = stock_data.get('current')
        high52w = stock_data.get('high52w')
        low52w = stock_data.get('low52w')
        if price is None and high52w is None and low52w is None:
            return

        bench_code = self._current_bench_code(stock.stock_code)
        try:
            closes = StockKline.get_recent_closes(stock.id, limit=30)
            ret_5d = n_day_return(closes, 5)
            ret_20d = n_day_return(closes, 20)

            bench_closes = StockBenchKline.get_recent_closes(bench_code, limit=30)
            bench_ret_5d = n_day_return(bench_closes, 5)
            bench_ret_20d = n_day_return(bench_closes, 20)

            thresholds = StockIndicatorConfig.resolve_for(stock.id, self._indicator_defaults())
            trade_date = time.strftime('%Y-%m-%d')
            saved = StockIndicator.compute_and_save(
                stock.id, trade_date, bench_code,
                {
                    'price': price, 'high52w': high52w, 'low52w': low52w,
                    'ret_5d': ret_5d, 'ret_20d': ret_20d,
                    'bench_ret_5d': bench_ret_5d, 'bench_ret_20d': bench_ret_20d,
                },
                thresholds,
            )
            if not saved:
                return
            flags = saved.get('flags')
            combo = is_combo_hit(flags)
            # 口径一：四条同时成立（单条命中率太高，不符合策略）
            self._emit_indicator_alarm(
                stock, SUBTYPE_COMBO, saved, bench_code, trade_date, hit=combo,
            )
            # 口径二：52 周新低 + 52 周回撤 同时成立。
            # 四项全中时 combo 已覆盖这两项，不再重复发一封。
            self._emit_indicator_alarm(
                stock, SUBTYPE_LOW_DRAWDOWN, saved, bench_code, trade_date,
                hit=(not combo) and is_low_drawdown_hit(flags),
            )
        except Exception:
            self._bump_stat('errors')
            logger.exception('指标采集/判定失败 stock=%s', stock.stock_code)

    def _emit_indicator_alarm(self, stock, subtype, saved, bench_code, trade_date, hit):
        """
        单条指标告警：命中才走冷却+落库+发信；**未命中时清除该指标的冷却**。

        清除的原因与价格告警一致（D-03）：条件消失后再出现应能重新告警。
        """
        key = make_alarm_key(stock.id, ALARM_TYPE_INDICATOR, subtype=subtype)
        if not hit:
            self._indicator_throttle.clear(key)
            return False

        try:
            subject, body = build_indicator_alarm(
                stock.stock_name, subtype, saved['metrics'], saved['thresholds'], bench_code
            )
        except Exception:
            self._bump_stat('errors')
            logger.exception('构造指标告警文案失败 stock=%s subtype=%s',
                             stock.stock_code, subtype)
            return False

        fired = self._emit_alarm(
            stock, key, subject, body,
            alarm_type=ALARM_TYPE_INDICATOR, alarm_subtype=subtype,
            throttle=self._indicator_throttle,
        )
        if fired:
            StockIndicator.mark_notified(stock.id, trade_date)
        return fired

    # ------------------------------------------------------------------
    # 估值+超跌双层选股（010）
    # ------------------------------------------------------------------
    def _maybe_auto_backfill(self):
        """
        异步补齐新增代码的估值历史：登记待补代码 → 小批量拉取 → 写历史表。

        刻意不放在「新增订单」请求里同步执行：外部行情请求会拖慢接口、触发限流；
        队列按 stock_code 去重，成功即 done，失败按冷却时间重试。
        回补只写 stock_valuation_history，策略快照待下一轮 _check_strategy 重算。
        """
        if not getattr(self.config, 'VAL_ENABLED', True):
            return
        if not getattr(self.config, 'VAL_AUTO_BACKFILL_ENABLED', True):
            return
        if not XueqiuToken.TOKEN:
            return

        min_rows = int(getattr(self.config, 'VAL_MIN_HISTORY_DAYS', 250) or 250)
        StockValuationBackfill.ensure_pending(min_rows=min_rows)

        limit = max(1, int(getattr(self.config, 'VAL_AUTO_BACKFILL_BATCH', 2) or 2))
        days = max(1, int(getattr(self.config, 'VAL_AUTO_BACKFILL_DAYS', 750) or 750))
        retry_hours = max(
            1, int(getattr(self.config, 'VAL_AUTO_BACKFILL_RETRY_HOURS', 24) or 24))

        for task in StockValuationBackfill.get_pending(limit=limit):
            code = task.get('stock_code')
            try:
                fetched, targets, saved = StockValuationHistory.backfill_code(code, days=days)
            except Exception as exc:
                StockValuationBackfill.mark_failed(code, str(exc), retry_hours)
                logger.warning('自动回补估值历史失败 stock=%s: %s', code, exc)
                continue

            StockValuationBackfill.mark_done(code)
            logger.info('自动回补估值历史完成 stock=%s 拉到 %s 行 写入 %s 行（%s 份订单）',
                        code, fetched, saved, targets)

    def _strategy_defaults(self):
        """
        把配置里的全局 `VAL_*` 参数取出来；缺少某项时用 DEFAULT_PARAMS 兜底。

        刻意不用 `self.config.X` 直取：测试与其他调用方可能传入最小配置对象
        （与 `_indicator_defaults` 同理）。
        """
        return {
            'min_history_days': getattr(self.config, 'VAL_MIN_HISTORY_DAYS',
                                         DEFAULT_PARAMS['min_history_days']),
            'cheap_percentile': getattr(self.config, 'VAL_CHEAP_PERCENTILE',
                                         DEFAULT_PARAMS['cheap_percentile']),
            'val_min_hits': getattr(self.config, 'VAL_MIN_HITS',
                                     DEFAULT_PARAMS['val_min_hits']),
            'drawdown_normal_pct': getattr(self.config, 'VAL_DRAWDOWN_NORMAL_PCT',
                                           DEFAULT_PARAMS['drawdown_normal_pct']),
            'drawdown_global_pct': getattr(self.config, 'VAL_DRAWDOWN_GLOBAL_PCT',
                                           DEFAULT_PARAMS['drawdown_global_pct']),
            'rebound_confirm_pct': getattr(self.config, 'VAL_REBOUND_CONFIRM_PCT',
                                           DEFAULT_PARAMS['rebound_confirm_pct']),
            'rel_weak_window': getattr(self.config, 'VAL_REL_WEAK_WINDOW',
                                       DEFAULT_PARAMS['rel_weak_window']),
            'rel_weak_pct': getattr(self.config, 'VAL_REL_WEAK_PCT',
                                    DEFAULT_PARAMS['rel_weak_pct']),
            'panic_window': getattr(self.config, 'VAL_PANIC_WINDOW',
                                     DEFAULT_PARAMS['panic_window']),
            'panic_vol_lookback': getattr(self.config, 'VAL_PANIC_VOL_LOOKBACK',
                                          DEFAULT_PARAMS['panic_vol_lookback']),
            'panic_k': getattr(self.config, 'VAL_PANIC_K',
                               DEFAULT_PARAMS['panic_k']),
            'short_min_hits': getattr(self.config, 'VAL_SHORT_MIN_HITS',
                                      DEFAULT_PARAMS['short_min_hits']),
        }

    def _check_strategy(self, stock, stock_data):
        """
        采集估值历史 → 双层判定 → 幂等落库 → 命中告警（010 选股策略）。

        约定：
        - 当日 PE/PB 先落 `stock_valuation_history`（估值组「自身历史」的唯一来源，
          冷启动期不足 1 年的标的估值组整组判 False，属预期行为不报错）；
        - S2 的基准复用 006 的机制与缓存（`_current_bench_code` / `stock_bench_kline`）；
        - 全球标的按 `stock_code` 前缀判定（010 §8-1）；
        - 只有两层同时通过（`combo_hit`）才产生一条告警；未命中时清除冷却，
          条件消失后再出现仍能重新告警（与价格/指标告警语义一致）；
        - 单只标的异常不影响整轮循环。
        """
        if not getattr(self.config, 'VAL_ENABLED', True):
            return

        pe = stock_data.get('pe_ttm')
        pb = stock_data.get('pb')
        pcf = stock_data.get('pcf')
        price = stock_data.get('current')
        if pe is None and pb is None and price is None:
            return

        trade_date = time.strftime('%Y-%m-%d')
        try:
            # 1) 当日估值历史落库（幂等，同一天重复写只更新值）
            StockValuationHistory.upsert(stock.id, trade_date, pe, pb, pcf)

            # 2) 拉取自身历史与行情序列
            history_limit = int(getattr(self.config, 'VAL_HISTORY_LIMIT', 320) or 320)
            pe_history, pb_history, pcf_history = StockValuationHistory.get_recent_values(
                stock.id, limit=history_limit)
            # 实时行情源（雪球 quote / 降级快照）都没有 PCF，PCF 序列来自雪球 K 线
            # 回补（stock_valuation_history.pcf）。用最近一条已入库值作为现值，
            # 否则 V3 恒 False，估值组「三选二」退化成「PE 与 PB 必须双中」。
            current_pcf = pcf if pcf is not None else (pcf_history[-1] if pcf_history else None)

            # 个股级策略参数覆盖（010 选股策略）——逐字段覆盖 NULL 继承，与 IND 同设计
            params = StockStrategyConfig.resolve_for(stock.id, self._strategy_defaults())
            kline_limit = int(getattr(self.config, 'VAL_KLINE_LIMIT', 80) or 80)
            closes = StockKline.get_recent_closes(stock.id, limit=kline_limit)

            # 3) 相对基准（按股票市场映射——A股→沪深300、港股→恒生、美股→标普500）
            bench_code = self._current_bench_code(stock.stock_code)
            bench_closes = StockBenchKline.get_recent_closes(
                bench_code, limit=params['rel_weak_window'] + 5)
            ret_20d = n_day_return(closes, params['rel_weak_window'])
            bench_ret_20d = n_day_return(bench_closes, params['rel_weak_window'])

            saved = StockStrategy.compute_and_save(
                stock.id, trade_date, bench_code,
                {
                    'current_pe': pe, 'pe_history': pe_history,
                    'current_pb': pb, 'pb_history': pb_history,
                    'current_pcf': current_pcf, 'pcf_history': pcf_history,
                    'price': price,
                    'high52w': stock_data.get('high52w'),
                    'low52w': stock_data.get('low52w'),
                    'ret_20d': ret_20d, 'bench_ret_20d': bench_ret_20d,
                    'closes': closes,
                    'is_global': is_global_code(stock.stock_code),
                },
                params,
            )
            if not saved:
                return

            hit = saved.get('combo_hit')
            key = make_alarm_key(stock.id, ALARM_TYPE_STRATEGY,
                                 subtype=STRATEGY_SUBTYPE_COMBO)
            if not hit:
                self._strategy_throttle.clear(key)
                return

            try:
                subject, body = build_strategy_alarm(
                    stock.stock_name, saved, params, bench_code,
                    stock_code=stock.stock_code)
            except Exception:
                self._bump_stat('errors')
                logger.exception('构造策略告警文案失败 stock=%s', stock.stock_code)
                return

            fired = self._emit_alarm(
                stock, key, subject, body,
                alarm_type=ALARM_TYPE_STRATEGY, alarm_subtype=STRATEGY_SUBTYPE_COMBO,
                throttle=self._strategy_throttle,
            )
            if fired:
                StockStrategy.mark_notified(stock.id, trade_date)
        except Exception:
            self._bump_stat('errors')
            logger.exception('策略采集/判定失败 stock=%s', stock.stock_code)

    def _check_ratio_alarm(self, stock, info, current, alarm_type, metric_name):
        """PE / PB 类告警（三档阈值，判定规则一致）。"""
        if not info or current is None:
            return

        valueone = getattr(info, f'{metric_name}_valueone', None)
        valuetwo = getattr(info, f'{metric_name}_valuetwo', None)
        valuethree = getattr(info, f'{metric_name}_valuethree', None)

        gear = determine_lower_gear(current, valueone, valuetwo, valuethree)
        if gear is None:
            self._throttle.clear_prefix(alarm_key_prefix(stock.id, alarm_type) + ':')
            return

        threshold = threshold_of(gear, valueone, valuetwo, valuethree)
        subject, body = build_gear_alarm(
            stock.stock_name, alarm_type, gear, current, threshold
        )
        self._emit_alarm(
            stock, make_alarm_key(stock.id, alarm_type, gear), subject, body,
            alarm_type=alarm_type, alarm_level=gear,
        )

    # ------------------------------------------------------------------
    # 单只股票检查
    # ------------------------------------------------------------------
    def _persist_quote(self, stock, stock_data):
        """
        把行情快照回写数据库：PE/PB → ``stock_master``，现价 → ``stock_warehouse``。

        :return: 现价回写成功时返回 warehouse 对象（告警判定要用它读阈值），
                 否则返回 None——沿用 check_and_alert 原有的"无 warehouse 就不判价格告警"语义。
        """
        try:
            StockMaster.update(
                id=stock.id,
                current_pe=stock_data.get('pe_ttm'),
                current_pb=stock_data.get('pb'),
            )
        except Exception:
            self._bump_stat('errors')
            logger.exception('回写 PE/PB 失败 stock=%s', stock.stock_code)

        try:
            warehouse = StockWarehouse.get_by_stock_master_id(stock.id)
            if warehouse:
                StockWarehouse.update_by_stock_master_id(
                    stock_master_id=stock.id, current_price=stock_data.get('current')
                )
                return warehouse
        except Exception:
            self._bump_stat('errors')
            logger.exception('回写当前价格失败 stock=%s', stock.stock_code)
        return None

    def check_and_alert(self, stock):
        """检查单只股票：刷新行情 → 落库 → 判定告警。异常不外抛。"""
        # 收到停止信号时不再发起新的网络请求，避免工作线程迟迟退不掉
        if self._stop_event.is_set():
            return

        self._bump_stat('checks')

        try:
            # 同一代码被多人持有时会产出多行订单，本轮只真正取一次行情
            stock_data = self._shared_result(
                'quote', stock.stock_code,
                lambda: self.get_stock_data(stock.stock_code),
            )
        except Exception:
            self._bump_stat('errors')
            logger.exception('获取行情时发生未预期错误 stock=%s', stock.stock_code)
            return
        if not stock_data:
            return

        current = stock_data.get('current')
        logger.debug('行情快照 stock=%s current=%s pe=%s pb=%s',
                     stock.stock_code, current, stock_data.get('pe_ttm'), stock_data.get('pb'))

        # 1) + 2) 回写 PE/PB 与现价
        warehouse = self._persist_quote(stock, stock_data)

        # 3) 采集并保存 K 线（失败不影响告警判定）
        self._sync_kline(stock)

        # 4) 指标采集与判定（006 指标监控）
        self._check_indicators(stock, stock_data)

        # 4.5) 估值历史落库 + 双层选股判定（010 选股策略）
        self._check_strategy(stock, stock_data)

        # 5) 告警判定
        try:
            if warehouse:
                self._check_price_alarms(stock, warehouse, current)
            self._check_ratio_alarm(
                stock, StockPe.get_by_stock_master_id(stock.id),
                stock_data.get('pe_ttm'), ALARM_TYPE_PE, 'pe',
            )
            self._check_ratio_alarm(
                stock, StockPb.get_by_stock_master_id(stock.id),
                stock_data.get('pb'), ALARM_TYPE_PB, 'pb',
            )
        except Exception:
            self._bump_stat('errors')
            logger.exception('告警判定失败 stock=%s', stock.stock_code)

    def _sync_kline(self, stock):
        """拉取并落库 K 线，异常仅记录不中断。"""
        if self._xueqiu_backoff_remaining() > 0:
            return
        try:
            # 与行情同理：同一代码的 K 线本轮只拉一次
            kline_df = self._shared_result(
                'kline', stock.stock_code,
                lambda: StockKline.get_kline_data_from_snowball(stock.stock_code, days=40),
            )
            if kline_df is None or len(kline_df) == 0:
                logger.warning('未获取到 K 线数据 stock=%s(%s)', stock.stock_name, stock.stock_code)
                return
            saved_count = StockKline.save_kline_data(stock.id, stock.stock_code, kline_df, stock.stock_name)
            logger.debug('K 线数据已保存 stock=%s(%s) count=%s', stock.stock_name, stock.stock_code, saved_count)
        except Exception:
            self._bump_stat('errors')
            logger.exception('处理 K 线数据出错 stock=%s', stock.stock_code)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def _process_stocks(self, stocks):
        """
        并发处理一批活跃订单。

        使用常驻线程池（而非每轮新建），停止时可被 ``shutdown_executor`` 取消排队任务。
        """
        if self._stop_event.is_set():
            return

        executor = self._get_executor()
        futures = []
        for row in stocks:
            if not self.is_running or self._stop_event.is_set():
                break
            stock = self._to_stock_object(row)
            try:
                futures.append(executor.submit(self.check_and_alert, stock))
            except RuntimeError:
                # 线程池已关闭（正在退出），停止派发新任务
                logger.debug('线程池已关闭，停止派发本轮剩余任务')
                break

        for future in concurrent.futures.as_completed(futures):
            try:
                future.result()
            except concurrent.futures.CancelledError:
                pass
            except Exception:
                self._bump_stat('errors')
                logger.exception('监控子任务出现未捕获异常')

    @staticmethod
    def _to_stock_object(row):
        """把查询结果字典转换为 StockMaster 对象。"""
        return StockMaster(
            id=row['id'],
            stock_name=row['stock_name'],
            stock_code=row['stock_code'],
            target_pettm=row.get('target_pettm'),
            current_pe=row.get('current_pe'),
            target_pb=row.get('target_pb'),
            current_pb=row.get('current_pb'),
            status=row.get('status'),
            created_at=row.get('created_at'),
            updated_at=row.get('updated_at'),
            # 归属人：告警邮件要发给谁、按谁的开关决定
            user_id=row.get('user_id'),
        )

    def monitor_loop(self):
        """
        监控主循环。异常不中断循环，退避后继续。

        **非交易时段照常采集**（2026-10-23，见 spec/changes/2026-10-23-offhours-collection.md）：
        收盘后 / 午休 / 周末不再跳过整轮，行情、K 线、指标、告警判定全部照跑，
        只是两处放慢——每只标的的拉取节流更长、每轮之间多睡一段。
        """
        logger.info('监控循环启动 pid=%s', os.getpid())

        while self.is_running:
            # 每日汇总邮件：与交易时段无关（默认 08:30 在非交易时段），故放在时段判断之前
            try:
                self._maybe_send_daily_summary()
            except Exception:
                self._bump_stat('errors')
                logger.exception('每日汇总邮件处理失败')

            # 告警邮件失败补发（P1-2）：与雪球无关（SMTP），同样放在退避检查之前
            try:
                self._maybe_retry_alarm_mails()
            except Exception:
                self._bump_stat('errors')
                logger.exception('告警邮件补发处理失败')

            # 雪球退避期（Token 失效/限流）：整轮跳过，等退避结束再试
            backoff = self._xueqiu_backoff_remaining()
            if backoff > 0:
                if self._sleep(min(backoff, self.config.MONITOR_OFF_HOURS_SLEEP)):
                    break
                continue

            self._bump_stat('rounds')
            self.stats['last_round_at'] = time.strftime('%Y-%m-%d %H:%M:%S')

            try:
                limit = max(1, int(self.config.MONITOR_MAX_STOCKS or 1))
                # 取样排序即轮转：`get_active_stocks` 按 `updated_at ASC`（最久没被采集
                # 的排前面），已采集的标的 `updated_at` 变新自然沉到队尾。
                # 不再用内存 offset 翻页——那会让「最该补采的」被跳过，
                # 且进程重启后 offset 归零，最小 id 永远排在队尾轮不到。
                stocks = StockMaster.get_active_stocks(limit=limit)
                if len(stocks) >= limit:
                    # 本轮正好取满：下一轮自动接着补更旧的那些
                    logger.warning(
                        '本轮活跃订单达到上限 %s 条，下轮将优先补采更久未被采集的标的；'
                        '建议调大 MONITOR_MAX_STOCKS 以免单只标的监控间隔过长',
                        limit)
                # 新增代码的估值历史自动回补：异步小批量，失败留队列按冷却重试
                self._maybe_auto_backfill()

                # 先把本轮涉及的所有市场基准同步好（A/HK/US 各按需），
                # 再进 _process_stocks——后续指标/策略判定取基准日线时不会缺数据。
                self._maybe_sync_bench(stock_codes=[s['stock_code'] for s in stocks])
                # 每轮清空共享缓存：跨轮复用会拿昨天的行情去判今天的告警
                self._reset_round_cache()
                if not stocks:
                    logger.debug('没有活跃订单，休眠 %ss', self.config.MONITOR_ERROR_SLEEP)
                    if self._sleep(self.config.MONITOR_ERROR_SLEEP):
                        break
                    continue
                logger.debug('本轮待处理订单数=%s', len(stocks))
                self._process_stocks(stocks)

                # 轮间隔：只要当前有**任何一只**活跃股票在自己的市场活跃时段，
                # 就用紧轮间隔（默认 30s）——保证至少一个市场在活跃时监控不松；
                # 全部市场都非活跃时才放慢（1800s）。
                # 之前只看 A股 is_trading_time()，美股一整夜都被当作"非交易"松着。
                if stocks and any(
                        is_trading_time_for_stock(s['stock_code']) for s in stocks):
                    interval = self.config.MONITOR_ROUND_INTERVAL
                else:
                    interval = self.config.MONITOR_OFF_HOURS_ROUND_INTERVAL
                if self._sleep(interval):
                    break
            except Exception:
                self._bump_stat('errors')
                logger.exception('监控循环发生错误，退避后继续')
                if self._sleep(self.config.MONITOR_ERROR_SLEEP):
                    break

        logger.info('监控循环退出')


# 全局监控实例
monitor = StockMonitor()
