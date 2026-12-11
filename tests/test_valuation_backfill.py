# -*- coding: utf-8 -*-
"""
估值历史回补链路的解析器单测（models/stock_valuation.py）。

只测纯解析函数 `split_snowball_kline`（雪球 K 线 payload → 估值历史行），
不做网络/数据库调用。
"""
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from models.stock_valuation import StockValuationBackfill, StockValuationHistory

# 与雪球真实返回同构的最小 payload（列顺序与 indicator 一致）
_PAYLOAD = {
    'data': {
        'column': ['timestamp', 'volume', 'open', 'high', 'low', 'close', 'chg',
                   'percent', 'turnoverrate', 'amount', 'volume_post', 'amount_post',
                   'pe', 'pb', 'ps', 'pcf', 'market_capital'],
        'item': [
            # 2024-01-02（ts 毫秒）
            [1704153600000, 100, 10.0, 10.5, 9.9, 10.2, 0.2, 2.0, 1.0, 1e8,
             None, None, 20.9, 7.88, 10.3, 27.26, 1.88e12],
            # 含 None 估值（亏损日）：pe/pb 为 None 应保留 None 而不是 0
            [1704240000000, 100, 10.0, 10.5, 9.9, 10.2, 0.2, 2.0, 1.0, 1e8,
             None, None, None, None, 10.3, None, None],
            # 脏行（timestamp 非法）：应被跳过
            ['bad', 100, 10.0, 10.5, 9.9, 10.2, 0.2, 2.0, 1.0, 1e8,
             None, None, 20.9, 7.88, 10.3, 27.26, 1.88e12],
        ],
    }
}


class SplitSnowballKlineTest(unittest.TestCase):
    def test_parse_rows(self):
        rows = StockValuationHistory.split_snowball_kline(_PAYLOAD)
        self.assertEqual(len(rows), 2)  # 脏行被跳过
        first = rows[0]
        self.assertEqual(first[0], date(2024, 1, 2))
        self.assertAlmostEqual(first[1], 20.9)   # pe
        self.assertAlmostEqual(first[2], 7.88)   # pb
        self.assertAlmostEqual(first[3], 27.26)  # pcf
        self.assertAlmostEqual(first[4], 1.88e12)  # market_capital

    def test_none_values_kept(self):
        rows = StockValuationHistory.split_snowball_kline(_PAYLOAD)
        self.assertIsNone(rows[1][1])  # pe None
        self.assertIsNone(rows[1][2])  # pb None
        self.assertIsNone(rows[1][3])  # pcf None

    def test_missing_pe_pb_columns(self):
        payload = {'data': {'column': ['timestamp', 'volume', 'close'],
                           'item': [[1704153600000, 1, 10.0]]}}
        self.assertEqual(StockValuationHistory.split_snowball_kline(payload), [])

    def test_no_pcf_columns_ok(self):
        # pcf/market_capital 缺失不报错，置 None（老版本端点兼容）
        payload = {'data': {'column': ['timestamp', 'pe', 'pb'],
                            'item': [[1704153600000, 20.9, 7.88]]}}
        rows = StockValuationHistory.split_snowball_kline(payload)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0][3])
        self.assertIsNone(rows[0][4])

    def test_bad_payload(self):
        self.assertEqual(StockValuationHistory.split_snowball_kline(None), [])
        self.assertEqual(StockValuationHistory.split_snowball_kline({}), [])
        self.assertEqual(StockValuationHistory.split_snowball_kline({'data': {}}), [])


class BackfillCodeTest(unittest.TestCase):
    """按代码回补：一次拉取，写全部持有该代码的订单行。"""

    def test_fetch_once_and_write_all_ids(self):
        rows = [(date(2024, 1, 2), 20.9, 7.88, None, None)]
        with mock.patch('models.stock_valuation.XueqiuToken.TOKEN', 'token'), \
                mock.patch('models.stock_valuation.ball.set_token') as set_token, \
                mock.patch.object(StockValuationHistory, 'fetch_snowball_rows',
                                  return_value=rows) as fetch, \
                mock.patch.object(StockValuationHistory, 'execute_query',
                                  return_value=[{'id': 1}, {'id': 2}]) as query, \
                mock.patch.object(StockValuationHistory, 'backfill_rows',
                                  side_effect=[10, 10]) as write:
            fetched, targets, saved = StockValuationHistory.backfill_code('SZ300750', days=750)

        self.assertEqual((fetched, targets, saved), (1, 2, 20))
        set_token.assert_called_once_with('token')
        fetch.assert_called_once_with('SZ300750', 750)
        query.assert_called_once_with(
            "SELECT id FROM stock_master WHERE stock_code = %s", ('SZ300750',))
        self.assertEqual(write.call_count, 2)

    def test_missing_token_raises(self):
        with mock.patch('models.stock_valuation.XueqiuToken.TOKEN', ''):
            with self.assertRaises(RuntimeError):
                StockValuationHistory.backfill_code('SZ300750')


class BackfillQueueTest(unittest.TestCase):
    """自动回补队列 SQL 与状态流转（mock execute，不连真实库）。"""

    def test_ensure_pending_filters_active_short_codes(self):
        captured = {}

        def fake_update(query, params=None):
            captured['query'] = query
            captured['params'] = params
            return 3

        with mock.patch.object(StockValuationBackfill, 'execute_update',
                               side_effect=fake_update):
            self.assertEqual(StockValuationBackfill.ensure_pending(250), 3)

        sql = ' '.join(captured['query'].split())
        self.assertIn("CAST(sm.status AS CHAR) = 'active'", sql)
        self.assertIn('HAVING rows_cnt < %s', sql)
        self.assertIn('COLLATE utf8mb4_unicode_ci', sql)
        self.assertIn('WHERE b.id IS NULL', sql)
        self.assertEqual(captured['params'], ('pending', 250))

    def test_get_pending_includes_due_failed_only(self):
        captured = {}

        def fake_query(query, params=None):
            captured['query'] = query
            captured['params'] = params
            return [{'stock_code': 'SZ300750'}]

        with mock.patch.object(StockValuationBackfill, 'execute_query',
                               side_effect=fake_query):
            rows = StockValuationBackfill.get_pending(5)

        self.assertEqual(rows, [{'stock_code': 'SZ300750'}])
        self.assertEqual(captured['params'], ('pending', 'failed', 5))
        self.assertIn('next_retry_at <= NOW()', captured['query'])

    def test_mark_done_and_mark_failed(self):
        done = {}
        failed = {}

        def fake_done(query, params=None):
            done['query'], done['params'] = query, params
            return 1

        def fake_failed(query, params=None):
            failed['query'], failed['params'] = query, params
            return 1

        with mock.patch.object(StockValuationBackfill, 'execute_update',
                               side_effect=fake_done):
            self.assertTrue(StockValuationBackfill.mark_done('SZ300750'))
        with mock.patch.object(StockValuationBackfill, 'execute_update',
                               side_effect=fake_failed):
            self.assertTrue(StockValuationBackfill.mark_failed('SZ300750', '429', 12))

        self.assertIn("status = %s", done['query'])
        self.assertEqual(done['params'], ('done', 'SZ300750'))
        self.assertIn('next_retry_at', failed['query'])
        self.assertEqual(failed['params'][0], 'failed')
        self.assertEqual(failed['params'][1], '429')
        self.assertEqual(failed['params'][2], 12)
        self.assertEqual(failed['params'][3], 'SZ300750')


class AutoBackfillMonitorTest(unittest.TestCase):
    """监控线程小批量处理：成功 done，失败 failed 并进入冷却。"""

    def setUp(self):
        from models.stock_monitor import StockMonitor
        self.monitor = object.__new__(StockMonitor)
        self.monitor.config = SimpleNamespace(
            VAL_ENABLED=True,
            VAL_AUTO_BACKFILL_ENABLED=True,
            VAL_MIN_HISTORY_DAYS=250,
            VAL_AUTO_BACKFILL_BATCH=2,
            VAL_AUTO_BACKFILL_DAYS=750,
            VAL_AUTO_BACKFILL_RETRY_HOURS=24,
        )

    def test_processes_batch_and_marks_results(self):
        with mock.patch('models.stock_monitor.XueqiuToken.TOKEN', 'token'), \
                mock.patch.object(StockValuationBackfill, 'ensure_pending') as ensure, \
                mock.patch.object(StockValuationBackfill, 'get_pending',
                                  return_value=[{'stock_code': 'SZ300750'},
                                                {'stock_code': 'SH600519'}]) as get, \
                mock.patch.object(StockValuationHistory, 'backfill_code',
                                  side_effect=[(750, 2, 1500), RuntimeError('429')]) as backfill, \
                mock.patch.object(StockValuationBackfill, 'mark_done') as done, \
                mock.patch.object(StockValuationBackfill, 'mark_failed') as failed:
            self.monitor._maybe_auto_backfill()

        ensure.assert_called_once_with(min_rows=250)
        get.assert_called_once_with(limit=2)
        self.assertEqual(backfill.call_count, 2)
        backfill.assert_any_call('SZ300750', days=750)
        backfill.assert_any_call('SH600519', days=750)
        done.assert_called_once_with('SZ300750')
        failed.assert_called_once_with('SH600519', '429', 24)

    def test_disabled_config_skips_everything(self):
        self.monitor.config.VAL_AUTO_BACKFILL_ENABLED = False
        with mock.patch.object(StockValuationBackfill, 'ensure_pending') as ensure:
            self.monitor._maybe_auto_backfill()
        ensure.assert_not_called()


if __name__ == '__main__':
    unittest.main()
