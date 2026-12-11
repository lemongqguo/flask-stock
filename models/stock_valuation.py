"""
估值+超跌双层选股数据模型（010 估值+超跌双层选股策略）。

包含两块：
- `StockValuationHistory`：PE/PB 日频估值历史表 `stock_valuation_history`，
  按 `(stock_master_id, trade_date)` 幂等 upsert，是估值组「自身历史分位」的数据来源
  （冷启动：历史不足 1 年估值组整组判 False，可用 `backfill_valuation.py` 一次性回补）；
- `StockStrategy`：策略判定快照表 `stock_strategy`，每轮监控落一条当日快照
  （同 `stock_indicator` 的幂等模式），记录五条 flag 与两组结论。

本模块与 `models/stock_indicator.py` 同风格：不 import pandas，
判定逻辑全部委托给纯函数模块 `utils/strategy_rules.py`。
"""
import logging

import pysnowball as ball

from config import Config, XueqiuToken
from models.base import BaseModel
from utils.strategy_rules import evaluate_strategy
from utils.trading_time import snowball_trade_date
from utils.snowball_errors import describe as describe_xueqiu_error
from utils.snowball_errors import parse_xueqiu_error

logger = logging.getLogger(__name__)


def _flag(value):
    """BOOL → TINYINT（0/1）。"""
    return 1 if value else 0


class StockValuationHistory(BaseModel):
    """PE/PB 日频估值历史（估值组 V1/V2 的自身历史序列）。"""

    table_name = 'stock_valuation_history'

    @classmethod
    def upsert(cls, stock_master_id, trade_date, pe_ttm, pb, pcf=None, market_capital=None):
        """
        幂等写入当日估值快照（每轮监控调用，同一天重复写只更新值）。

        值为 None 的字段**保留旧值**（COALESCE 语义）：行情快照里没有
        pcf / market_capital（只有回补链路会写），日常刷新不允许把它们抹掉。

        :return: True 表示执行成功
        """
        query = ("INSERT INTO stock_valuation_history "
                 "(stock_master_id, trade_date, pe_ttm, pb, pcf, market_capital) "
                 "VALUES (%s, %s, %s, %s, %s, %s) "
                 "ON DUPLICATE KEY UPDATE pe_ttm = COALESCE(VALUES(pe_ttm), pe_ttm), "
                 "pb = COALESCE(VALUES(pb), pb), "
                 "pcf = COALESCE(VALUES(pcf), pcf), "
                 "market_capital = COALESCE(VALUES(market_capital), market_capital)")
        try:
            cls.execute_update(query, (stock_master_id, trade_date, pe_ttm, pb, pcf, market_capital))
            return True
        except Exception:
            logger.exception('保存估值历史失败 stock_master_id=%s trade_date=%s',
                             stock_master_id, trade_date)
            return False

    @staticmethod
    def split_snowball_kline(payload):
        """
        把雪球 K 线返回拆成 [(trade_date, pe, pb, pcf, market_capital)]，**不用 pandas**。

        雪球 kline 端点自带估值指标列（pe / pb / ps / pcf / market_capital），
        是历史回补的唯一数据来源（010 §8-3）。
        缺 pe / pb / pcf / market_capital 列的返回按解析失败处理。

        :return: 解析失败返回 []
        """
        if not isinstance(payload, dict) or 'data' not in payload:
            return []
        data = payload['data']
        columns = data.get('column') or []
        items = data.get('item') or []
        if not columns or not items:
            return []

        try:
            idx_ts = columns.index('timestamp')
            idx_pe = columns.index('pe')
            idx_pb = columns.index('pb')
        except ValueError:
            logger.warning('雪球 K 线缺少 timestamp/pe/pb 列返回: %s', columns)
            return []
        # pcf / market_capital 为 V3 预留列，缺失时置 None 不报错
        idx_pcf = columns.index('pcf') if 'pcf' in columns else -1
        idx_cap = columns.index('market_capital') if 'market_capital' in columns else -1

        rows = []
        for item in items:
            try:
                ts = int(item[idx_ts])
                trade_date = snowball_trade_date(ts)
                pe = float(item[idx_pe]) if item[idx_pe] is not None else None
                pb = float(item[idx_pb]) if item[idx_pb] is not None else None
                pcf = float(item[idx_pcf]) if (idx_pcf >= 0 and item[idx_pcf] is not None) else None
                market_capital = (float(item[idx_cap])
                                  if (idx_cap >= 0 and item[idx_cap] is not None) else None)
            except (TypeError, ValueError):
                continue
            rows.append((trade_date, pe, pb, pcf, market_capital))
        return rows

    @classmethod
    def fetch_snowball_rows(cls, stock_code, days=750):
        """
        拉取并拆分雪球 K 线估值序列。调用方负责 set_token 与异常日志口径。

        :return: [(trade_date, pe, pb, pcf, market_capital)]；无可解析数据时抛 ValueError
        """
        rows = cls.split_snowball_kline(ball.kline(stock_code, 'day', days))
        if not rows:
            raise ValueError('未解析到估值历史数据')
        return rows

    @classmethod
    def backfill_from_snowball(cls, stock_master_id, stock_code, days=750):
        """
        从雪球拉取历史 K 线（自带 pe/pb/pcf/market_capital）并批量回写估值历史。

        供 `backfill_valuation.py`（根目录 CLI）调用；监控轮次不调用——
        回补是一次性动作，日常累积仍走 `upsert`。

        :param days: 回补窗口（交易日），默认 750（约 3 年，远超 250 日门槛）
        :return: 本次写入/更新的行数；失败返回 0
        """
        token = XueqiuToken.TOKEN
        if not token:
            logger.warning('未配置雪球 Token（环境变量 XUEQIU_TOKEN），跳过估值历史回补 %s',
                           stock_code)
            return 0

        try:
            ball.set_token(token)
            rows = cls.fetch_snowball_rows(stock_code, days)
        except Exception as exc:
            code, description = parse_xueqiu_error(exc)
            if code is None:
                logger.exception('获取估值历史 K 线失败（未知异常）stock=%s', stock_code)
            else:
                logger.warning('%s stock=%s', describe_xueqiu_error(code, description),
                               stock_code)
            return 0

        return cls.backfill_rows(stock_master_id, rows)

    @classmethod
    def backfill_code(cls, stock_code, days=750):
        """
        按股票代码回补：一次雪球请求，写入所有持有该代码的 stock_master_id。

        同一代码被多个用户持有时只拉一次雪球（自动回补队列/手动 CLI 共用此逻辑）。

        :return: (拉到的历史行数, 订单数, 写入/更新的行数)
        :raises RuntimeError/ValueError: Token 缺失或无可用历史，供调用方标记失败重试
        """
        token = XueqiuToken.TOKEN
        if not token:
            raise RuntimeError('未配置雪球 Token（环境变量 XUEQIU_TOKEN）')

        ball.set_token(token)
        rows = cls.fetch_snowball_rows(stock_code, days)
        targets = cls.execute_query(
            "SELECT id FROM stock_master WHERE stock_code = %s", (stock_code,))
        targets = targets or []

        saved = 0
        for target in targets:
            saved += cls.backfill_rows(target['id'], rows)
        return len(rows), len(targets), saved

    @classmethod
    def backfill_rows(cls, stock_master_id, rows):
        """
        把 [(trade_date, pe, pb, pcf, market_capital)] 批量回写估值历史。

        与拉取拆开的原因：同一代码可能被多个用户各自持有（多个 stock_master_id），
        回补脚本按代码去重后只需拉一次雪球，写多份订单行。

        :return: 本次写入/更新的行数；失败返回 0
        """
        if not rows:
            return 0
        # 分块批量 upsert：一行一条 SQL 会产生 750 次/股的往返，这里合成多值 INSERT
        chunk_size = 250
        saved = 0
        for start in range(0, len(rows), chunk_size):
            chunk = rows[start:start + chunk_size]
            values_clause = ', '.join(
                f'(%s, %s, %s, %s, %s, %s)' for _ in chunk
            )
            query = (
                f"INSERT INTO stock_valuation_history "
                f"(stock_master_id, trade_date, pe_ttm, pb, pcf, market_capital) "
                f"VALUES {values_clause} "
                f"ON DUPLICATE KEY UPDATE "
                f"pe_ttm = COALESCE(VALUES(pe_ttm), pe_ttm), "
                f"pb = COALESCE(VALUES(pb), pb), "
                f"pcf = COALESCE(VALUES(pcf), pcf), "
                f"market_capital = COALESCE(VALUES(market_capital), market_capital)"
            )
            params = []
            for trade_date, pe, pb, pcf, market_capital in chunk:
                params.extend((stock_master_id, trade_date, pe, pb, pcf, market_capital))
            try:
                saved += cls.execute_update(query, tuple(params))
            except Exception:
                logger.exception('批量回写估值历史失败 stock_master_id=%s chunk=%s-%s',
                                 stock_master_id, start, start + len(chunk))
        return saved

    @classmethod
    def get_recent_values(cls, stock_master_id, limit=300):
        """
        取该标的最近 `limit` 个交易日的估值历史，**升序**（旧 → 新）。

        历史行数从零开始每日累积——分位判定用的「自身历史」就是这张表。

        :return: (pe_list, pb_list, pcf_list)；无数据或查询失败返回 ([], [], [])
        """
        query = ("SELECT pe_ttm, pb, pcf FROM stock_valuation_history "
                 "WHERE stock_master_id = %s ORDER BY trade_date DESC LIMIT %s")
        try:
            rows = cls.execute_query(query, (stock_master_id, limit))
        except Exception:
            logger.exception('查询估值历史失败 stock_master_id=%s', stock_master_id)
            return [], [], []

        pe_list, pb_list, pcf_list = [], [], []
        for row in rows:
            pe = row.get('pe_ttm')
            pb = row.get('pb')
            pcf = row.get('pcf')
            if pe is not None:
                pe_list.append(pe)
            if pb is not None:
                pb_list.append(pb)
            if pcf is not None:
                pcf_list.append(pcf)
        pe_list.reverse()  # 查询是 DESC，这里转升序
        pb_list.reverse()
        pcf_list.reverse()
        return pe_list, pb_list, pcf_list


class StockValuationBackfill(BaseModel):
    """
    估值历史自动回补队列（按 stock_code 去重）。

    - 监控线程发现 active 标的估值历史不足时登记 pending；
    - 每轮小批量拉取雪球 K 线并写全部持有该代码的订单行；
    - 拉取成功即 done（即使数据源本身历史不足 250 天，也不反复重试）；
    - 拉取失败记 failed，并按 next_retry_at 冷却后重试。
    """
    table_name = 'stock_valuation_backfill'

    STATUS_PENDING = 'pending'
    STATUS_FAILED = 'failed'
    STATUS_DONE = 'done'

    @classmethod
    def ensure_pending(cls, min_rows=250):
        """
        登记估值历史不足的活跃代码；已有队列行（含 done/failed）不重复登记。

        :return: 新登记的代码行数；失败返回 0
        """
        query = """
        INSERT INTO stock_valuation_backfill (stock_code, status)
        SELECT t.stock_code, %s
        FROM (
            SELECT sm.stock_code, COUNT(v.id) AS rows_cnt
            FROM stock_master sm
            LEFT JOIN stock_valuation_history v ON v.stock_master_id = sm.id
            WHERE CAST(sm.status AS CHAR) = 'active'
            GROUP BY sm.stock_code
            HAVING rows_cnt < %s
        ) t
        LEFT JOIN stock_valuation_backfill b
          ON b.stock_code COLLATE utf8mb4_unicode_ci = t.stock_code COLLATE utf8mb4_unicode_ci
        WHERE b.id IS NULL
        """
        try:
            return cls.execute_update(query, (cls.STATUS_PENDING, int(min_rows)))
        except Exception:
            logger.exception('登记估值历史自动回补任务失败')
            return 0

    @classmethod
    def get_pending(cls, limit=2):
        """
        取待处理任务：pending，以及已到重试时间的 failed；done 永不再取。

        :return: [{'id':..., 'stock_code':..., 'attempts':...}]；失败返回 []
        """
        query = """
        SELECT id, stock_code, attempts
        FROM stock_valuation_backfill
        WHERE status = %s
           OR (status = %s AND (next_retry_at IS NULL OR next_retry_at <= NOW()))
        ORDER BY created_at ASC, id ASC
        LIMIT %s
        """
        try:
            return cls.execute_query(
                query, (cls.STATUS_PENDING, cls.STATUS_FAILED, max(1, int(limit or 1))))
        except Exception:
            logger.exception('查询估值历史自动回补任务失败')
            return []

    @classmethod
    def mark_done(cls, stock_code):
        """标记回补成功：清零错误信息与重试时间，保留 attempts 便于排查。"""
        query = """
        UPDATE stock_valuation_backfill
        SET status = %s, attempts = attempts + 1, last_error = NULL, next_retry_at = NULL
        WHERE stock_code = %s
        """
        try:
            return cls.execute_update(query, (cls.STATUS_DONE, stock_code)) > 0
        except Exception:
            logger.exception('更新估值历史回补完成状态失败 stock=%s', stock_code)
            return False

    @classmethod
    def mark_failed(cls, stock_code, error, retry_hours=24):
        """标记回补失败，并按 retry_hours 冷却后重试。"""
        message = str(error or 'unknown error')[:500]
        query = """
        UPDATE stock_valuation_backfill
        SET status = %s, attempts = attempts + 1, last_error = %s,
            next_retry_at = DATE_ADD(NOW(), INTERVAL %s HOUR)
        WHERE stock_code = %s
        """
        try:
            return cls.execute_update(
                query, (cls.STATUS_FAILED, message, max(1, int(retry_hours or 24)), stock_code)) > 0
        except Exception:
            logger.exception('更新估值历史回补失败状态失败 stock=%s', stock_code)
            return False


class StockStrategy(BaseModel):
    """策略判定快照（五条 flag + 两组结论 + 组合结果）。"""

    table_name = 'stock_strategy'

    # 可写字段（与 INSERT 保持一致，便于拼 UPDATE 子句）
    _SNAPSHOT_FIELDS = (
        'is_global', 'history_days', 'pcf_hist_days', 'price',
        'current_pe', 'current_pb', 'current_pcf', 'pe_p10', 'pb_p10', 'pcf_p10',
        'flag_v1', 'flag_v2', 'flag_v3', 'val_hits', 'val_group',
        'high52w', 'low52w', 'drawdown_52w', 'rebound_from_low', 'flag_s1',
        'ret_20d', 'bench_ret_20d', 'rs_20d', 'flag_s2',
        'ret_5d', 'sigma_5d', 'flag_s3',
        'short_hits', 'oversold_group', 'combo',
    )

    @classmethod
    def compute_and_save(cls, stock_master_id, trade_date, bench_code, snapshot,
                         params=None):
        """
        计算双层判定并幂等落库。

        :param snapshot: 见 `utils/strategy_rules.evaluate_strategy`
        :param params: 参数 dict，缺省用 DEFAULT_PARAMS
        :return: dict(metrics, flags, val_hits, short_hits, valuation_pass,
                      oversold_pass, combo_hit, params)；失败返回 None
        """
        try:
            result = evaluate_strategy(snapshot, params)
        except Exception:
            logger.exception('策略判定失败 stock_master_id=%s', stock_master_id)
            return None

        m = result['metrics']
        flags = result['flags']

        row = {
            'stock_master_id': stock_master_id,
            'trade_date': trade_date,
            'bench_code': bench_code,
            'is_global': _flag(m.get('is_global')),
            'history_days': m.get('history_days'),
            'pcf_hist_days': m.get('pcf_hist_days'),
            'price': m.get('price'),
            'current_pe': m.get('current_pe'),
            'current_pb': m.get('current_pb'),
            'current_pcf': m.get('current_pcf'),
            'pe_p10': m.get('pe_p10'),
            'pb_p10': m.get('pb_p10'),
            'pcf_p10': m.get('pcf_p10'),
            'flag_v1': _flag(flags.get('pe_percentile')),
            'flag_v2': _flag(flags.get('pb_percentile')),
            'flag_v3': _flag(flags.get('pcf_percentile')),
            'val_hits': result['val_hits'],
            'val_group': _flag(result['valuation_pass']),
            'high52w': m.get('high52w'),
            'low52w': m.get('low52w'),
            'drawdown_52w': m.get('drawdown_52w'),
            'rebound_from_low': m.get('rebound_from_low'),
            'flag_s1': _flag(flags.get('drawdown_rebound')),
            'ret_20d': m.get('ret_20d'),
            'bench_ret_20d': m.get('bench_ret_20d'),
            'rs_20d': m.get('rs_20d'),
            'flag_s2': _flag(flags.get('rs20')),
            'ret_5d': m.get('ret_5d'),
            'sigma_5d': m.get('sigma_5d'),
            'flag_s3': _flag(flags.get('panic5')),
            'short_hits': result['short_hits'],
            'oversold_group': _flag(result['oversold_pass']),
            'combo': _flag(result['combo_hit']),
        }

        # notified_at 刻意不进 UPDATE 子句——已通知状态不应被后续刷新覆盖掉
        # （与 stock_indicator 的 upsert 约定一致）。
        columns = ['stock_master_id', 'trade_date', 'bench_code'] + list(cls._SNAPSHOT_FIELDS)
        placeholders = ', '.join(['%s'] * len(columns))
        updates = ', '.join(f'{field} = VALUES({field})' for field in cls._SNAPSHOT_FIELDS)
        query = (
            f"INSERT INTO stock_strategy ({', '.join(columns)}) "
            f"VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {updates}"
        )
        params = tuple(row[column] for column in columns)

        try:
            cls.execute_update(query, params)
        except Exception:
            logger.exception('保存策略快照失败 stock_master_id=%s trade_date=%s',
                             stock_master_id, trade_date)
            return None

        return result

    @classmethod
    def get_latest_batch(cls, stock_master_ids):
        """
        批量取每个标的**最新交易日**的策略快照（一次查询，避免页面的 N+1）。

        :return: {stock_master_id: 快照行}；无快照的不出现在结果里；查询失败返回空 dict
        """
        if not stock_master_ids:
            return {}

        # 占位符只由元素个数生成，值一律参数化传入
        placeholders = ', '.join(['%s'] * len(stock_master_ids))
        query = f"""
        SELECT st.*
        FROM stock_strategy st
        JOIN (
            SELECT stock_master_id, MAX(trade_date) AS latest_date
            FROM stock_strategy
            WHERE stock_master_id IN ({placeholders})
            GROUP BY stock_master_id
        ) latest ON st.stock_master_id = latest.stock_master_id
              AND st.trade_date = latest.latest_date
        """
        try:
            rows = cls.execute_query(query, tuple(stock_master_ids))
        except Exception:
            logger.exception('查询最新策略快照失败 ids=%s', stock_master_ids)
            return {}
        return {row['stock_master_id']: row for row in rows}

    @classmethod
    def mark_notified(cls, stock_master_id, trade_date):
        """回写邮件通知时间。True 表示更新到行。"""
        query = ("UPDATE stock_strategy SET notified_at = NOW() "
                 "WHERE stock_master_id = %s AND trade_date = %s")
        try:
            return cls.execute_update(query, (stock_master_id, trade_date)) > 0
        except Exception:
            logger.exception('回写策略通知时间失败 stock_master_id=%s', stock_master_id)
            return False


class StockStrategyConfig(BaseModel):
    """
    单标的选股策略参数覆盖表（010 估值+超跌双层选股）。

    与 StockIndicatorConfig 同设计：逐字段覆盖、NULL=继承全局 VAL_*。
    覆盖字段清单见 utils/strategy_rules.RESOLVE_FIELDS（8 个 float 参数）。
    """

    table_name = 'stock_strategy_config'

    # 与 RESOLVE_FIELDS 完全一致，白名单过滤 upsert payload
    _UPSERT_ALLOWED = (
        'cheap_percentile',
        'drawdown_normal_pct',
        'drawdown_global_pct',
        'rebound_confirm_pct',
        'rel_weak_pct',
        'panic_k',
        'panic_window',
        'panic_vol_lookback',
    )

    @classmethod
    def get_by_stock_master_id(cls, stock_master_id):
        """取单标的策略参数覆盖行（dict，未配置返回 None）。"""
        query = "SELECT * FROM stock_strategy_config WHERE stock_master_id = %s LIMIT 1"
        try:
            rows = cls.execute_query(query, (stock_master_id,))
        except Exception:
            logger.exception('查询策略参数覆盖失败 stock_master_id=%s', stock_master_id)
            return None
        return rows[0] if rows else None

    @classmethod
    def get_map(cls, stock_master_ids):
        """
        批量取多个标的的策略参数覆盖（选股策略列表页回填用，避免 N+1）。

        :return: {stock_master_id: dict_row}；未配置的不出现在结果里；查询失败返回空 dict
        """
        if not stock_master_ids:
            return {}
        placeholders = ', '.join(['%s'] * len(stock_master_ids))
        query = (f"SELECT * FROM stock_strategy_config "
                 f"WHERE stock_master_id IN ({placeholders})")
        try:
            rows = cls.execute_query(query, tuple(stock_master_ids))
        except Exception:
            logger.exception('批量查询策略参数覆盖失败 ids=%s', stock_master_ids)
            return {}
        return {row['stock_master_id']: row for row in rows}

    @classmethod
    def upsert(cls, stock_master_id, **fields):
        """
        写入/更新单标的策略参数覆盖。只接受 `_UPSERT_ALLOWED` 白名单字段，未知字段忽略。

        :return: True 表示执行成功
        """
        payload = {k: v for k, v in fields.items() if k in cls._UPSERT_ALLOWED}
        if not payload:
            return False

        columns = ['stock_master_id'] + list(payload)
        placeholders = ', '.join(['%s'] * len(columns))
        updates = ', '.join(f'{k} = VALUES({k})' for k in payload)
        query = (
            f"INSERT INTO stock_strategy_config ({', '.join(columns)}) "
            f"VALUES ({placeholders}) "
            f"ON DUPLICATE KEY UPDATE {updates}"
        )
        params = tuple([stock_master_id] + [payload[k] for k in payload])
        try:
            cls.execute_update(query, params)
            return True
        except Exception:
            logger.exception('保存策略参数覆盖失败 stock_master_id=%s', stock_master_id)
            return False

    @classmethod
    def resolve_for(cls, stock_master_id, defaults=None):
        """
        取该标的最终生效的策略参数：全局默认 + 个股非空覆盖。

        :param defaults: 全局 VAL_* 字典（监控侧传入）；缺省用 DEFAULT_PARAMS
        """
        from utils.strategy_rules import resolve_strategy_params
        row = cls.get_by_stock_master_id(stock_master_id)
        return resolve_strategy_params(row, defaults)
