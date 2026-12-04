# -*- coding: utf-8 -*-
"""
AI 告警上下文注入（2026-11-17，第四批）：scope 门控 + 渲染 + 视图装载。

运行：python -m unittest tests.test_ai_alarm_context -v

约定：
- 「告警」是**附加**引用范围：scope 没勾时上下文连 alarms 键都不放，
  提示词完全不出现告警段，行为与旧版本一致（默认范围不含 alarm）；
- 勾了才在视图层查 `StockAlarm.get_by_stock_master_id(limit=5)`，查询失败降级为空列表；
- build_messages 渲染「近期系统告警」区域，无记录时明说「无记录」不编造；
- alarm 是附加项：基础四项齐全时只勾 alarm **不算**「收了窄」。

纯函数 + mock，不连库、不打模型接口。
"""
import datetime
import unittest
from unittest import mock

from models.stock_ai import DATA_SCOPES
from utils.ai_prompt import (
    PROMPT_VERSION,
    build_context,
    build_messages,
)


def _alarm_dict(text='浦发银行 现价 10.50 低于卖出价 11.00'):
    return {
        'alarm_time': datetime.datetime(2026, 11, 17, 14, 30),
        'alarm_type': 'price',
        'alarm_text': text,
    }


class _AlarmObject:
    """模型对象形态：build_context 的 pick 要同时兼容 dict 与对象。"""

    def __init__(self):
        self.alarm_time = datetime.datetime(2026, 11, 17, 15, 0)
        self.alarm_type = 'indicator'
        self.alarm_text = '浦发银行 52 周新低'


STOCK = {'stock_name': '浦发银行', 'stock_code': 'SH600000',
         'current_pe': 5.2, 'target_pettm': 6.0, 'current_pb': 0.55, 'target_pb': 0.6}


class AlarmScopeGatingTest(unittest.TestCase):
    """build_context：scope 门控与归一化。"""

    def test_default_scope_excludes_alarm(self):
        # scope=None（参数面板未保存范围）= 基础四项，alarms 键不出现
        context = build_context(STOCK, alarms=[_alarm_dict()])
        self.assertNotIn('alarms', context)
        self.assertNotIn('alarm', context['scope'])

    def test_scope_without_alarm_excludes_alarm(self):
        context = build_context(STOCK, scope=['quote', 'valuation'], alarms=[_alarm_dict()])
        self.assertNotIn('alarms', context)

    def test_scope_with_alarm_normalizes(self):
        context = build_context(STOCK, scope=['quote', 'alarm'], alarms=[_alarm_dict()])
        self.assertEqual(context['alarms'], [{
            'time': '2026-11-17 14:30',
            'type': 'price',
            'text': '浦发银行 现价 10.50 低于卖出价 11.00',
        }])

    def test_object_rows_supported(self):
        context = build_context(STOCK, scope=['alarm'], alarms=[_AlarmObject()])
        self.assertEqual(context['alarms'][0]['type'], 'indicator')
        self.assertEqual(context['alarms'][0]['time'], '2026-11-17 15:00')

    def test_truncated_to_five(self):
        rows = [_alarm_dict('告警 %d' % i) for i in range(8)]
        context = build_context(STOCK, scope=['alarm'], alarms=rows)
        self.assertEqual(len(context['alarms']), 5)

    def test_empty_alarms_renders_empty_list(self):
        # 勾了但没记录：给空列表（提示词会说明"无记录"），不是 None 也不是编造
        context = build_context(STOCK, scope=['alarm'], alarms=None)
        self.assertEqual(context['alarms'], [])

    def test_data_scopes_registers_alarm(self):
        self.assertIn('alarm', DATA_SCOPES)


class AlarmRenderTest(unittest.TestCase):
    """build_messages：告警段的有/无/空三态。"""

    def _messages(self, context):
        return build_messages(context)[-1]['content']

    def test_renders_alarm_section(self):
        context = build_context(STOCK, scope=['quote', 'alarm'], alarms=[_alarm_dict()])
        content = self._messages(context)
        self.assertIn('近期系统告警', content)
        self.assertIn('[2026-11-17 14:30] price：浦发银行 现价 10.50 低于卖出价 11.00', content)

    def test_renders_no_record_note(self):
        context = build_context(STOCK, scope=['quote', 'alarm'], alarms=[])
        content = self._messages(context)
        self.assertIn('近期系统告警：无记录', content)

    def test_no_alarm_section_when_not_scoped(self):
        context = build_context(STOCK, scope=['quote', 'valuation'])
        content = self._messages(context)
        self.assertNotIn('告警', content)

    def test_alarm_alone_is_not_restricted(self):
        # alarm 是附加项：基础四项齐全时只勾它不算"收了窄"，不出受限声明
        context = build_context(STOCK, scope=['quote', 'valuation', 'indicator', 'kline', 'alarm'],
                                alarms=[_alarm_dict()])
        content = self._messages(context)
        self.assertNotIn('本次仅允许引用以下数据', content)
        self.assertIn('近期系统告警', content)

    def test_missing_base_scope_is_restricted(self):
        context = build_context(STOCK, scope=['quote'], alarms=[_alarm_dict()])
        content = self._messages(context)
        self.assertIn('本次仅允许引用以下数据', content)


class LoadContextTest(unittest.TestCase):
    """视图层装载：scope 勾了才查库，失败降级不阻断分析。"""

    def _load(self, scope):
        from views import ai_analysis
        with mock.patch.object(ai_analysis, 'StockMaster') as master, \
                mock.patch.object(ai_analysis, 'can_manage', return_value=True), \
                mock.patch.object(ai_analysis, 'StockWarehouse') as warehouse, \
                mock.patch.object(ai_analysis, 'StockIndicator') as indicator, \
                mock.patch.object(ai_analysis, 'StockKline') as kline, \
                mock.patch.object(ai_analysis, 'StockAlarm') as alarm:
            master.get_by_id.return_value = STOCK
            warehouse.get_by_stock_master_id.return_value = None
            indicator.get_latest.return_value = None
            kline.get_recent_closes.return_value = []
            alarm.get_by_stock_master_id.return_value = [_alarm_dict()]
            return ai_analysis._load_context(1, scope=scope), alarm.get_by_stock_master_id

    def test_queries_when_scoped(self):
        (stock, context), get_alarms = self._load(['quote', 'alarm'])
        self.assertIsNotNone(stock)
        get_alarms.assert_called_once_with(1, limit=5)
        self.assertEqual(len(context['alarms']), 1)

    def test_skips_query_when_not_scoped(self):
        (_, context), get_alarms = self._load(['quote'])
        get_alarms.assert_not_called()
        self.assertNotIn('alarms', context)

    def test_query_failure_degrades_to_empty(self):
        from views import ai_analysis
        with mock.patch.object(ai_analysis, 'StockMaster') as master, \
                mock.patch.object(ai_analysis, 'can_manage', return_value=True), \
                mock.patch.object(ai_analysis, 'StockWarehouse'), \
                mock.patch.object(ai_analysis, 'StockIndicator'), \
                mock.patch.object(ai_analysis, 'StockKline'), \
                mock.patch.object(ai_analysis, 'StockAlarm') as alarm:
            master.get_by_id.return_value = STOCK
            alarm.get_by_stock_master_id.side_effect = RuntimeError('db down')
            stock, context = ai_analysis._load_context(1, scope=['quote', 'alarm'])
        self.assertIsNotNone(stock)
        self.assertEqual(context['alarms'], [])   # 查询失败按空列表，不阻断分析


class PromptVersionTest(unittest.TestCase):

    def test_version_bumped(self):
        # 提示词结构变了（告警段 → ai-007-v2；数据时效 / 置信度三档 → ai-007-v3），
        # 版本号必须递增以便报告留痕追溯
        self.assertEqual(PROMPT_VERSION, 'ai-007-v3')


if __name__ == '__main__':
    unittest.main()
