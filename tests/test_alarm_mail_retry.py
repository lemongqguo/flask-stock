# -*- coding: utf-8 -*-
"""
告警邮件失败补发（2026-11-17，P1-2）：list_unsent 查询契约 + 补发轮行为。

运行：python -m unittest tests.test_alarm_mail_retry -v

覆盖两条线：
- `StockAlarm.list_unsent`：只捞 pending / failed（skipped 是"故意不发"不补）、
  窗口与条数钳制、查询失败降级为空列表；
- `StockMonitor._maybe_retry_alarm_mails`：间隔闸（成败都计间隔，防重试风暴）、
  总开关关闭时**一行都不查**（否则回写会把 failed 改成 skipped）、
  成功回写 sent / 失败保持 failed / skipped 不回写、主题带【补发】前缀。

全部 mock，不连库、不发真实邮件。
"""
import datetime
import types
import unittest
from unittest import mock

from models.stock_alarm import StockAlarm
from models.stock_monitor import StockMonitor
from utils.alarm_rules import NOTIFY_FAILED, NOTIFY_PENDING, NOTIFY_SENT, NOTIFY_SKIPPED


def _monitor(**overrides):
    """最小配置的 StockMonitor：只带 __init__ 与补发轮用到的字段。"""
    config = {
        'ALARM_COOLDOWN_SECONDS': 14400,
        'XUEQIU_NOTICE_INTERVAL': 600,
        'ALARM_RETRY_ENABLED': True,
        'ALARM_MAIL_ENABLED': True,
        'ALARM_RETRY_INTERVAL': 1800,
        'ALARM_RETRY_WINDOW_HOURS': 24,
        'ALARM_RETRY_BATCH': 20,
    }
    config.update(overrides)
    return StockMonitor(config=types.SimpleNamespace(**config))


def _row(alarm_id=1, status=NOTIFY_FAILED, alarm_type='price'):
    return {
        'id': alarm_id,
        'alarm_time': datetime.datetime(2026, 11, 17, 14, 30),
        'alarm_text': '浦发银行 现价 10.50 低于卖出价 11.00',
        'alarm_type': alarm_type,
        'alarm_subtype': None,
        'alarm_level': 1,
        'notify_status': status,
        'stock_name': '浦发银行',
        'stock_code': 'SH600000',
        'user_id': 7,
    }


class ListUnsentTest(unittest.TestCase):
    """查询契约：状态集合 / 窗口 / 条数 / 失败降级。"""

    def _query(self, **kwargs):
        with mock.patch.object(StockAlarm, 'execute_query',
                               return_value=[_row()]) as execute:
            rows = StockAlarm.list_unsent(**kwargs)
        return rows, execute

    def test_returns_dict_rows(self):
        rows, _ = self._query()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['stock_name'], '浦发银行')

    def test_filters_pending_and_failed_only(self):
        _, execute = self._query()
        params = execute.call_args[0][1]
        self.assertEqual(params[0], NOTIFY_PENDING)
        self.assertEqual(params[1], NOTIFY_FAILED)
        # skipped 不在集合里：补发只会重复得到 skipped，还会刷掉设置改回来的机会
        self.assertNotIn(NOTIFY_SKIPPED, params)

    def test_hours_and_limit_passed_through(self):
        _, execute = self._query(hours=6, limit=5)
        params = execute.call_args[0][1]
        self.assertEqual(params[2], 6)
        self.assertEqual(params[3], 5)

    def test_hours_and_limit_clamped(self):
        _, execute = self._query(hours=0, limit=-3)
        params = execute.call_args[0][1]
        self.assertEqual(params[2], 1)   # 0 / 负值 → 至少 1 小时
        self.assertEqual(params[3], 1)   # 0 / 负值 → 至少 1 条

    def test_garbage_hours_falls_back_default(self):
        _, execute = self._query(hours='abc', limit=None)
        params = execute.call_args[0][1]
        self.assertEqual(params[2], 24)
        self.assertEqual(params[3], 20)

    def test_query_failure_returns_empty(self):
        with mock.patch.object(StockAlarm, 'execute_query', side_effect=RuntimeError('db down')):
            rows = StockAlarm.list_unsent()
        self.assertEqual(rows, [])


class MaybeRetryAlarmMailsTest(unittest.TestCase):
    """补发轮行为：开关 / 间隔 / 三态回写 / 主题。"""

    def setUp(self):
        self.monitor = _monitor()

    def _run(self, rows, send_status=NOTIFY_SENT, **monitor_overrides):
        """跑一轮补发：list_unsent 与发信都打桩，返回 (monitor, update_mock, send_mock)。"""
        monitor = _monitor(**monitor_overrides)
        with mock.patch.object(StockAlarm, 'list_unsent', return_value=rows) as list_unsent, \
                mock.patch.object(StockAlarm, 'update_notify_status') as update, \
                mock.patch.object(monitor, '_send_alert_mail_status',
                                  return_value=send_status) as send:
            result = monitor._maybe_retry_alarm_mails()
        return monitor, update, send, list_unsent, result

    def test_disabled_switch_skips_query(self):
        monitor, update, send, list_unsent, result = self._run([], ALARM_RETRY_ENABLED=False)
        self.assertFalse(result)
        list_unsent.assert_not_called()
        send.assert_not_called()

    def test_mail_master_off_skips_query(self):
        # 总开关关闭时一行都不查：回写会把 failed 改成 skipped，重新打开也补不回来
        monitor, update, send, list_unsent, result = self._run([], ALARM_MAIL_ENABLED=False)
        self.assertFalse(result)
        list_unsent.assert_not_called()

    def test_sent_writes_back(self):
        monitor, update, send, _, result = self._run([_row()], send_status=NOTIFY_SENT)
        self.assertTrue(result)
        update.assert_called_once_with(1, NOTIFY_SENT)
        self.assertEqual(monitor.stats['alarm_retry'],
                         {'at': monitor._alarm_retry_last['at'],
                          'scanned': 1, 'sent': 1, 'failed': 0, 'skipped': 0})

    def test_failed_keeps_status(self):
        # SMTP 仍坏：保持 failed 等下一轮（间隔已置位，不会立刻重试）
        monitor, update, send, _, result = self._run([_row()], send_status=NOTIFY_FAILED)
        self.assertFalse(result)
        update.assert_not_called()

    def test_skipped_keeps_status(self):
        # 开关/收件人未就绪：不回写，保留 pending/failed 原状
        monitor, update, send, _, result = self._run([_row(status=NOTIFY_PENDING)],
                                                     send_status=NOTIFY_SKIPPED)
        self.assertFalse(result)
        update.assert_not_called()

    def test_empty_rows_sends_nothing(self):
        monitor, update, send, _, result = self._run([])
        self.assertFalse(result)
        send.assert_not_called()
        update.assert_not_called()

    def test_interval_gates_second_round(self):
        # 成败都计间隔：SMTP 挂掉时若每轮重试会打成日志与连接风暴
        monitor, update, send, list_unsent, _ = self._run([_row()], send_status=NOTIFY_FAILED)
        self.assertEqual(list_unsent.call_count, 1)
        with mock.patch.object(StockAlarm, 'list_unsent', return_value=[]) as second:
            monitor._maybe_retry_alarm_mails()
        second.assert_not_called()

    def test_stop_event_breaks_loop(self):
        monitor = _monitor()
        monitor._stop_event.set()
        with mock.patch.object(StockAlarm, 'list_unsent', return_value=[_row(1), _row(2)]) as list_unsent, \
                mock.patch.object(StockAlarm, 'update_notify_status') as update, \
                mock.patch.object(monitor, '_send_alert_mail_status', return_value=NOTIFY_SENT) as send:
            result = monitor._maybe_retry_alarm_mails()
        self.assertFalse(result)
        send.assert_not_called()
        update.assert_not_called()

    def test_subject_and_owner_passed(self):
        monitor, update, send, _, _ = self._run([_row()], send_status=NOTIFY_SENT)
        subject, body = send.call_args[0][0], send.call_args[0][1]
        # 补发主题带【补发】前缀与原始告警时间，避免与首发混淆
        self.assertIn('【补发】', subject)
        self.assertIn('浦发银行', subject)
        self.assertIn('2026-11-17 14:30', subject)
        self.assertIn('失败补发', body)
        # 按订单归属人的开关与邮箱发（多用户数据隔离）
        self.assertEqual(send.call_args.kwargs['owner_user_id'], 7)
        self.assertEqual(send.call_args.kwargs['alarm_type'], 'price')

    def test_query_failure_counts_error(self):
        monitor = _monitor()
        with mock.patch.object(StockAlarm, 'list_unsent', side_effect=RuntimeError('db down')):
            result = monitor._maybe_retry_alarm_mails()
        self.assertFalse(result)
        self.assertEqual(monitor.stats['errors'], 1)


if __name__ == '__main__':
    unittest.main()
