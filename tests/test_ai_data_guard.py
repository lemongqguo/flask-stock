# -*- coding: utf-8 -*-
"""
AI 输出的代码层闸门 + 多轮追问（2026-11-17，007）：可信度 / 引用校验 / 降级 / 多轮。

运行：python -m unittest tests.test_ai_data_guard -v

背景：提示词只能约束方向，兜底必须落在代码里。本模块锁五件事：
- `data_age_days()` 把 trade_date 换成"距今几天"，解析不了返回 None（不拿 0 冒充很新）；
- `data_reliability()` 按「已选范围完整度 × 范围广度 × 新鲜度」算确定性可信度；
- `verify_supports()` 把"写了数字但一个都对不上给定数据"的依据标出来（防幻觉）；
- `finalize_report()` 在指标缺失 / 可信度过低时把方向性评级降为「持有」；
- `build_followup_messages()` 是真正的多轮：数据块只出现一次，历史问答按顺序回放。

纯函数 + mock，不连库、不打模型接口。
"""
import datetime
import unittest
from unittest import mock

from config import Config
from utils.ai_prompt import (
    MAX_FOLLOWUP_TURNS,
    build_context,
    build_followup_messages,
    build_messages,
    data_age_days,
    data_reliability,
    finalize_report,
    max_age_days,
    parse_report,
    verify_supports,
    warn_days,
)

TODAY = datetime.date(2026, 11, 17)

STOCK = {
    'stock_name': '贵州茅台', 'stock_code': 'SH600519',
    'current_pe': 18.7, 'target_pettm': 25.0,
    'current_pb': 8.1, 'target_pb': 9.0,
}

INDICATOR = {
    'trade_date': TODAY, 'price': 1500.0,
    'high52w': 1800.0, 'low52w': 1200.0,
    'pct_from_low52w': 25.0, 'drawdown_52w': -16.7,
    'ret_5d': 1.2, 'ret_20d': 3.4, 'rs_20d': -1.5, 'rs_5d_ratio': 1.0,
    'flag_low52w': 0, 'flag_drawdown': 0, 'flag_rs20': 0, 'flag_rs5': 0,
}

FULL_SCOPE = ['quote', 'valuation', 'indicator', 'kline']


def _context(indicator=INDICATOR, scope=None, today=TODAY, warehouse=None):
    return build_context(STOCK, warehouse=warehouse or {'current_price': 1500.0},
                         indicator=indicator, closes=None,
                         scope=scope or FULL_SCOPE, today=today)


class DataAgeTest(unittest.TestCase):

    def test_parses_date_and_string(self):
        self.assertEqual(data_age_days(TODAY, today=TODAY), 0)
        self.assertEqual(data_age_days('2026-11-14', today=TODAY), 3)
        self.assertEqual(data_age_days(datetime.datetime(2026, 11, 14, 15, 0), today=TODAY), 3)

    def test_missing_or_invalid_returns_none(self):
        # None ≠ 0：不知道数据哪天，就不能当成"很新"
        self.assertIsNone(data_age_days(None))
        self.assertIsNone(data_age_days(''))
        self.assertIsNone(data_age_days('不是日期'))

    def test_future_date_clamped(self):
        self.assertEqual(data_age_days('2026-11-20', today=TODAY), 0)

    def test_context_carries_age(self):
        self.assertEqual(_context()['data_age_days'], 0)
        old = dict(INDICATOR, trade_date=datetime.date(2026, 11, 10))
        self.assertEqual(_context(indicator=old)['data_age_days'], 7)


class ReliabilityTest(unittest.TestCase):

    def test_full_data_scores_high(self):
        reliability = data_reliability(_context())
        self.assertEqual(reliability['score'], 100)
        self.assertEqual(reliability['level'], '高')
        self.assertEqual(reliability['missing'], [])
        self.assertFalse(reliability['stale'])

    def test_missing_indicator_lists_fields(self):
        reliability = data_reliability(_context(indicator=None))
        for field in ('high52w', 'low52w', 'drawdown_52w', 'rs_20d'):
            self.assertIn(field, reliability['missing'])
        self.assertLess(reliability['score'], 45)
        self.assertEqual(reliability['level'], '低')

    def test_old_data_penalised(self):
        old = dict(INDICATOR, trade_date=datetime.date(2026, 11, 14))   # 3 天前正好不扣
        fresh = data_reliability(_context())
        stale = data_reliability(_context(indicator=dict(old, trade_date=datetime.date(2026, 11, 5))))
        self.assertFalse(data_reliability(_context(indicator=old))['stale'])
        self.assertTrue(stale['stale'])
        self.assertLess(stale['score'], fresh['score'])

    def test_narrow_scope_does_not_score_full(self):
        narrow = data_reliability(_context(scope=['quote']))
        self.assertEqual(narrow['missing'], [])          # 已选范围内没缺
        self.assertLess(narrow['score'], 100)            # 但广度不足，不能满分

    def test_alarm_only_has_no_score(self):
        reliability = data_reliability(_context(scope=['alarm']))
        self.assertIsNone(reliability['score'])

    def test_thresholds_read_config(self):
        with mock.patch.object(Config, 'AI_DATA_WARN_DAYS', 5), \
                mock.patch.object(Config, 'AI_DATA_MAX_AGE_DAYS', 20):
            self.assertEqual(warn_days(), 5)
            self.assertEqual(max_age_days(), 20)


class SupportsVerificationTest(unittest.TestCase):

    def setUp(self):
        self.context = _context()

    def test_number_from_context_is_verified(self):
        self.assertEqual(verify_supports(['PE 18.7 倍，低于目标 25 倍'], self.context), [])
        self.assertEqual(verify_supports(['52 周回撤 -16.7%'], self.context), [])

    def test_hallucinated_number_flagged(self):
        flagged = verify_supports(['毛利率 91.5%，行业第一'], self.context)
        self.assertEqual(flagged, ['毛利率 91.5%，行业第一'])

    def test_qualitative_line_not_judged(self):
        self.assertEqual(verify_supports(['趋势偏强，量能温和'], self.context), [])

    def test_one_hit_is_enough(self):
        # 5 不在数据里，但 1.2 在：一条依据里至少一个数字命中即视为可核对
        self.assertEqual(verify_supports(['近 5 日涨跌 1.2%'], self.context), [])


class FinalizeReportTest(unittest.TestCase):

    def _report(self, verdict='买入', supports=None):
        return {'verdict': verdict, 'confidence': 85.0, 'confidence_level': '高',
                'summary': 's', 'points': [], 'supports': supports or [],
                'risks': [], 'disclaimer': 'd', 'raw': '', 'parsed': True}

    def test_caps_directional_verdict_when_indicator_missing(self):
        report = finalize_report(self._report(), _context(indicator=None))
        self.assertEqual(report['verdict'], '持有')
        self.assertTrue(report['verdict_capped'])
        self.assertIn('指标快照', report['degrade_reason'])

    def test_keeps_verdict_when_data_complete(self):
        report = finalize_report(self._report(), _context())
        self.assertEqual(report['verdict'], '买入')
        self.assertFalse(report['degraded'])

    def test_flags_unverified_supports(self):
        report = finalize_report(self._report(supports=['净利率 55.5%']), _context())
        self.assertEqual(report['unverified_supports'], ['净利率 55.5%'])

    def test_hold_is_not_reported_as_capped(self):
        report = finalize_report(self._report(verdict='持有'), _context(indicator=None))
        self.assertTrue(report['degraded'])
        self.assertFalse(report['verdict_capped'])


class PromptFreshnessTest(unittest.TestCase):

    def test_renders_age_and_stale_warning(self):
        old = dict(INDICATOR, trade_date=datetime.date(2026, 11, 10))
        content = build_messages(_context(indicator=old))[-1]['content']
        self.assertIn('距今 7 天', content)
        self.assertIn('最新数据已是 7 天前', content)

    def test_unknown_date_is_explicit(self):
        context = _context()
        context['data_age_days'] = None
        content = build_messages(context)[-1]['content']
        self.assertIn('无法确定数据日期', content)

    def test_missing_fields_rendered(self):
        content = build_messages(_context(indicator=None))[-1]['content']
        self.assertIn('缺失字段', content)
        self.assertIn('52 周最高', content)

    def test_asks_for_confidence_level(self):
        content = build_messages(_context())[-1]['content']
        self.assertIn('请按要求输出 JSON', content)


class MultiTurnFollowupTest(unittest.TestCase):

    def setUp(self):
        self.context = _context()
        self.history = [
            {'question': '能加仓吗？', 'answer': '可以分批。'},
            {'question': '分几批？', 'answer': '两到三批。'},
        ]

    def test_history_is_replayed_in_order(self):
        messages = build_followup_messages(self.context, '每批多少？', {'summary': '上一轮'}, self.history)
        self.assertEqual([m['role'] for m in messages],
                         ['system', 'user', 'assistant', 'user', 'assistant', 'user'])
        self.assertEqual(messages[1]['content'], '能加仓吗？')
        self.assertEqual(messages[2]['content'], '可以分批。')
        self.assertEqual(messages[-1]['content'], '每批多少？')

    def test_data_block_appears_once(self):
        messages = build_followup_messages(self.context, '继续', None, self.history)
        blob = '\n'.join(m['content'] for m in messages)
        self.assertEqual(blob.count('现价：'), 1, '数据块只能出现在 system 里一次')

    def test_only_recent_turns_kept(self):
        many = [{'question': 'q%d' % i, 'answer': 'a%d' % i} for i in range(MAX_FOLLOWUP_TURNS + 2)]
        messages = build_followup_messages(self.context, '最后', None, many)
        # system + 最近 3 轮 × 2 + 当前问题
        self.assertEqual(len(messages), 1 + MAX_FOLLOWUP_TURNS * 2 + 1)
        self.assertEqual(messages[1]['content'], 'q2')

    def test_incomplete_turns_skipped(self):
        messages = build_followup_messages(
            self.context, '继续', None,
            [{'question': '只有问题', 'answer': ''}, {'answer': '只有回答'}])
        self.assertEqual([m['role'] for m in messages], ['system', 'user'])


class ParseLevelTest(unittest.TestCase):

    def test_level_from_string(self):
        report = parse_report('{"verdict": "买入", "confidence_level": "高", "supports": []}')
        self.assertEqual(report['confidence_level'], '高')
        self.assertEqual(report['confidence'], 85.0)

    def test_old_numeric_confidence_mapped(self):
        report = parse_report('{"verdict": "持有", "confidence": 72, "supports": []}')
        self.assertEqual(report['confidence_level'], '中')
        self.assertEqual(report['confidence'], 72.0)

    def test_points_clipped(self):
        payload = '{"verdict": "持有", "points": ["%s"], "supports": []}' % ('长' * 120)
        report = parse_report(payload)
        self.assertTrue(report['points'][0].endswith('…'))
        self.assertLessEqual(len(report['points'][0]), 81)


class StaleGuardTest(unittest.TestCase):
    """视图层：过期数据直接拒绝，不浪费一次模型调用。"""

    def test_fresh_context_passes(self):
        from views import ai_analysis
        with mock.patch.object(ai_analysis, 'max_age_days', return_value=10):
            self.assertEqual(ai_analysis._stale_message({'data_age_days': 10}), '')

    def test_stale_context_blocked(self):
        from views import ai_analysis
        with mock.patch.object(ai_analysis, 'max_age_days', return_value=10):
            message = ai_analysis._stale_message({'data_age_days': 11})
        self.assertIn('11 天前', message)
        self.assertIn('采集', message)

    def test_unknown_age_not_blocked(self):
        from views import ai_analysis
        self.assertEqual(ai_analysis._stale_message({'data_age_days': None}), '')


if __name__ == '__main__':
    unittest.main()
