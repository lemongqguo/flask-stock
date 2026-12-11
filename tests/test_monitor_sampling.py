# -*- coding: utf-8 -*-
"""
监控取样公平性（2026-12-09）：低 id 不能因为排序而永远排不到。

运行：/opt/src/flask-stock/stockvenv/bin/python -m unittest tests.test_monitor_sampling -v

背景（实测）：
- 监控一轮要跑完全部活跃标的（受全局抓取节流限制，一轮常要二三十分钟），
  而进程可能在此期间重启；
- 原先 `get_active_stocks` 用 `ORDER BY id DESC`，最小 id 永远排在队尾，
  每次重启都从最大 id 重新开始 → 队尾的老订单**永远轮不到**
  （实测 id=1 的 PE/PB 停留在 2026-12-08，同代码的 id=95 已更新到 12-09）；
- 内存态 offset 轮转救不了：进程重启后 offset 归零。

本文件钉死两条：
1. 取样按 `updated_at ASC`（最久没被采集的排前面），状态存在数据库里，重启不丢；
2. `StockMaster.update()` 显式写 `updated_at = NOW()`——MySQL 的
   `ON UPDATE CURRENT_TIMESTAMP` 只在列值真的变化时才刷新，写入相同 PE/PB
   不触发，会让「行情没动的标的」永远钉在队首、反过来饿死别人。

mock 只打 `execute_query` / `execute_update`，不连真实库。
"""
import unittest
from unittest import mock

from models.stock_master import StockMaster


class GetActiveStocksTest(unittest.TestCase):
    """取样排序：最久未被采集的排前面，而不是按 id 倒序。"""

    def test_orders_by_updated_at_ascending(self):
        captured = {}

        def fake_query(query, params=None):
            captured['query'] = query
            captured['params'] = params
            return []

        with mock.patch.object(StockMaster, 'execute_query', side_effect=fake_query):
            StockMaster.get_active_stocks(limit=100)

        sql = ' '.join(captured['query'].split())
        self.assertIn('ORDER BY updated_at ASC, id ASC', sql)
        # 不能残留 id DESC：那正是低 id 永远排不到的根因
        self.assertNotIn('id DESC', sql)

    def test_still_filters_active(self):
        captured = {}

        def fake_query(query, params=None):
            captured['query'] = query
            captured['params'] = params
            return []

        with mock.patch.object(StockMaster, 'execute_query', side_effect=fake_query):
            StockMaster.get_active_stocks(limit=50)

        sql = ' '.join(captured['query'].split())
        self.assertIn("status AS CHAR) = 'active'", sql)
        self.assertEqual(captured['params'], (50, 0))

    def test_limit_and_offset_are_sanitized(self):
        """limit/offset 为 0 或负数时兜底，避免生成非法 LIMIT。"""
        captured = {}

        def fake_query(query, params=None):
            captured['params'] = params
            return []

        with mock.patch.object(StockMaster, 'execute_query', side_effect=fake_query):
            StockMaster.get_active_stocks(limit=0, offset=-5)

        self.assertEqual(captured['params'], (1, 0))

    def test_query_failure_returns_empty_list(self):
        """取样失败不能让监控整轮崩掉。"""
        with mock.patch.object(StockMaster, 'execute_query', side_effect=RuntimeError('boom')):
            self.assertEqual(StockMaster.get_active_stocks(limit=10), [])


class UpdateRefreshesTimestampTest(unittest.TestCase):
    """update() 必须显式刷新 updated_at，否则排序键会失效。"""

    def test_update_writes_updated_at_explicitly(self):
        captured = {}

        def fake_update(query, params=None):
            captured['query'] = query
            captured['params'] = params
            return 1

        with mock.patch.object(StockMaster, 'execute_update', side_effect=fake_update):
            StockMaster.update(id=95, current_pe=10.60, current_pb=2.40)

        sql = ' '.join(captured['query'].split())
        self.assertIn('updated_at = NOW()', sql)
        self.assertEqual(captured['params'], (10.60, 2.40, 95))

    def test_update_rejects_non_whitelisted_fields(self):
        """白名单外的字段（含 user_id）不得写进 SQL。"""
        captured = {}

        def fake_update(query, params=None):
            captured['query'] = query
            captured['params'] = params
            return 1

        with mock.patch.object(StockMaster, 'execute_update', side_effect=fake_update):
            StockMaster.update(id=95, user_id=2, current_pe=10.60)

        sql = ' '.join(captured['query'].split())
        self.assertNotIn('user_id', sql)
        # id 只作为 WHERE 条件，不得出现在 SET 子句里
        self.assertNotIn('SET id', sql)
        self.assertEqual(captured['params'], (10.60, 95))

    def test_update_with_no_valid_field_is_noop(self):
        """没有任何白名单字段时不发 SQL（避免空 SET）。"""
        with mock.patch.object(StockMaster, 'execute_update') as update:
            self.assertTrue(StockMaster.update(id=95, user_id=2))
        update.assert_not_called()


if __name__ == '__main__':
    unittest.main()
