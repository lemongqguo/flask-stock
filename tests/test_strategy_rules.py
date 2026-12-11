# -*- coding: utf-8 -*-
"""
010 估值+超跌双层选股的判定纯函数单测（utils/strategy_rules.py）。

覆盖：分位计算、五条判定（V1/V2/S1/S2/S3）的命中/未命中/缺数据语义、
估值组 1 年前置门槛、组合 AND 关系、告警文案。
全部为纯函数测试，无数据库/网络依赖。
"""
import unittest

from utils.strategy_rules import (
    DEFAULT_PARAMS,
    SUBTYPE_S1,
    SUBTYPE_S2,
    SUBTYPE_S3,
    SUBTYPE_V1,
    SUBTYPE_V2,
    build_strategy_alarm,
    check_cheap,
    check_drawdown_rebound,
    check_panic5,
    evaluate_strategy,
    is_global_code,
    percentile_of_history,
)

# 构造一条 260 天的估值历史（1..260，P10 ≈ 26.9）
LONG_HISTORY = [float(x) for x in range(1, 261)]

# 构造 76 条收盘价：基准交替 100/101（σ ≈ 1），最后 5 日暴跌
def _crash_closes(rebound_last=72.0):
    closes = [100.0 if i % 2 == 0 else 101.0 for i in range(76)]
    closes[-5:] = [95.0, 90.0, 85.0, 80.0, rebound_last]
    return closes


def _full_snapshot(**overrides):
    """估值+超跌全命中的标准输入；关键字参数覆盖单项。"""
    snapshot = {
        'current_pe': 5.0,       # 远低于 P10 ≈ 26.9
        'pe_history': LONG_HISTORY,
        'current_pb': 5.0,
        'pb_history': LONG_HISTORY,
        'price': 63.0,           # 反弹后现价
        'high52w': 100.0,
        'low52w': 60.0,          # 回撤 (100-60)/100 = 40%
        'ret_20d': -20.0,        # 跑输基准 20pp
        'bench_ret_20d': 0.0,
        'closes': _crash_closes(),
        'is_global': False,
    }
    snapshot.update(overrides)
    return snapshot


class PercentileTest(unittest.TestCase):
    def test_basic(self):
        self.assertAlmostEqual(percentile_of_history([1.0, 2.0, 3.0], 50), 2.0)

    def test_single(self):
        self.assertEqual(percentile_of_history([7.0], 10), 7.0)

    def test_empty_and_none(self):
        self.assertIsNone(percentile_of_history([], 10))
        self.assertIsNone(percentile_of_history(None, 10))

    def test_unsorted_input(self):
        # 乱序输入应得到与排序后一致的结果
        self.assertEqual(percentile_of_history([3.0, 1.0, 2.0], 50), 2.0)


class CheapDecileTest(unittest.TestCase):
    def test_hit(self):
        self.assertTrue(check_cheap(5.0, LONG_HISTORY, 10.0))

    def test_miss(self):
        self.assertFalse(check_cheap(50.0, LONG_HISTORY, 10.0))

    def test_negative_current_not_cheap(self):
        self.assertFalse(check_cheap(-5.0, LONG_HISTORY, 10.0))

    def test_negative_history_filtered(self):
        # 历史里的负值剔除；当前值低于剩余序列的 P10
        history = [-5.0] + [float(x) for x in range(1, 101)]
        self.assertTrue(check_cheap(5.0, history, 10.0))

    def test_missing_data(self):
        self.assertFalse(check_cheap(None, LONG_HISTORY, 10.0))
        self.assertFalse(check_cheap(5.0, None, 10.0))
        self.assertFalse(check_cheap(5.0, [], 10.0))


class GlobalCodeTest(unittest.TestCase):
    def test_a_share(self):
        self.assertFalse(is_global_code('SH600000'))
        self.assertFalse(is_global_code('SZ002027'))

    def test_global(self):
        self.assertTrue(is_global_code('HK00700'))
        self.assertTrue(is_global_code('AAPL'))

    def test_empty(self):
        self.assertFalse(is_global_code(''))


class DrawdownReboundTest(unittest.TestCase):
    def test_hit(self):
        # 回撤 40% ≥ 30%，现价 63 = 低点 60 × 1.05（反弹恰好达标，含等号）
        self.assertTrue(check_drawdown_rebound(63.0, 100.0, 60.0, 30.0, 5.0))

    def test_no_rebound(self):
        self.assertFalse(check_drawdown_rebound(62.0, 100.0, 60.0, 30.0, 5.0))

    def test_drawdown_not_enough(self):
        # 回撤只有 20%
        self.assertFalse(check_drawdown_rebound(85.0, 100.0, 80.0, 30.0, 5.0))

    def test_global_threshold(self):
        # 全球标的阈值 25%：回撤 26% 达标，反弹 5%+ 也达标
        self.assertTrue(check_drawdown_rebound(78.0, 100.0, 74.0, 25.0, 5.0))

    def test_missing_data(self):
        self.assertFalse(check_drawdown_rebound(None, 100.0, 60.0, 30.0, 5.0))
        self.assertFalse(check_drawdown_rebound(63.0, None, 60.0, 30.0, 5.0))


class Panic5Test(unittest.TestCase):
    def test_hit(self):
        self.assertTrue(check_panic5(_crash_closes(), 2.0))

    def test_flat_baseline_no_sigma(self):
        # 基准全平 σ=0 → 不判定（宁可不报，不可误报）
        self.assertFalse(check_panic5([100.0] * 80, 2.0))

    def test_insufficient_data(self):
        self.assertFalse(check_panic5([100.0] * 50, 2.0))

    def test_mild_drop_miss(self):
        # 只跌约 1.5%（基准 σ ≈ 1%，在 2σ 以内属正常波动）
        self.assertFalse(check_panic5(_crash_closes(99.5), 2.0))


class EvaluateStrategyTest(unittest.TestCase):
    def test_full_hit(self):
        result = evaluate_strategy(_full_snapshot())
        self.assertTrue(result['flags'][SUBTYPE_V1])
        self.assertTrue(result['flags'][SUBTYPE_V2])
        self.assertTrue(result['flags'][SUBTYPE_S1])
        self.assertTrue(result['flags'][SUBTYPE_S2])
        self.assertTrue(result['flags'][SUBTYPE_S3])
        self.assertEqual(result['val_hits'], 2)
        self.assertEqual(result['short_hits'], 3)
        self.assertTrue(result['valuation_pass'])
        self.assertTrue(result['oversold_pass'])
        self.assertTrue(result['combo_hit'])

    def test_history_gate(self):
        # 估值历史不足 1 年：估值组整组 False，即使超跌组全中 combo 也不命中
        result = evaluate_strategy(_full_snapshot(
            pe_history=[10.0] * 100, pb_history=[10.0] * 100))
        self.assertFalse(result['valuation_pass'])
        self.assertFalse(result['flags'][SUBTYPE_V1])
        self.assertFalse(result['combo_hit'])
        # 超跌组不受历史门槛影响
        self.assertTrue(result['oversold_pass'])
        self.assertEqual(result['metrics']['history_days'], 100)

    def test_oversold_two_of_three(self):
        # 超跌组 3 选 2：S2 未中（只跑输 5pp）仍应通过
        result = evaluate_strategy(_full_snapshot(ret_20d=-5.0))
        self.assertFalse(result['flags'][SUBTYPE_S2])
        self.assertEqual(result['short_hits'], 2)
        self.assertTrue(result['oversold_pass'])
        self.assertTrue(result['combo_hit'])

    def test_oversold_one_of_three_fails(self):
        # S1 未中（回撤只有 20%）+ S2 未中 → 超跌组不过
        result = evaluate_strategy(_full_snapshot(
            high52w=100.0, low52w=80.0, price=85.0, ret_20d=-5.0))
        self.assertFalse(result['flags'][SUBTYPE_S1])
        self.assertFalse(result['oversold_pass'])
        self.assertFalse(result['combo_hit'])

    def test_valuation_one_of_two_fails(self):
        # 估值组当前只有 V1/V2 两条、需全中：PB 不便宜 → 估值组不过
        result = evaluate_strategy(_full_snapshot(current_pb=100.0))
        self.assertFalse(result['flags'][SUBTYPE_V2])
        self.assertFalse(result['valuation_pass'])
        self.assertFalse(result['combo_hit'])

    def test_global_uses_25pct(self):
        # 全球标的用 25% 阈值：回撤 26% 应命中
        result = evaluate_strategy(_full_snapshot(
            is_global=True, low52w=74.0, price=78.0))
        self.assertTrue(result['flags'][SUBTYPE_S1])

    def test_missing_data_never_fires(self):
        # 全空输入：一条都不命中，不抛异常
        result = evaluate_strategy({})
        self.assertEqual(result['val_hits'], 0)
        self.assertEqual(result['short_hits'], 0)
        self.assertFalse(result['combo_hit'])

    def test_partial_params_fallback_to_defaults(self):
        # 传入部分参数也应字段齐备（默认值兜底）：反弹阈值提到 50% 后 S1 应失配
        result = evaluate_strategy(_full_snapshot(), {'rebound_confirm_pct': 50.0})
        self.assertFalse(result['flags'][SUBTYPE_S1])
        # 其余参数仍按默认生效
        self.assertTrue(result['flags'][SUBTYPE_S3])

    def test_metrics_present(self):
        m = evaluate_strategy(_full_snapshot())['metrics']
        self.assertAlmostEqual(m['drawdown_52w'], -40.0)
        self.assertAlmostEqual(m['rebound_from_low'], 5.0)
        self.assertAlmostEqual(m['rs_20d'], -20.0)
        self.assertIsNotNone(m['pe_p10'])
        self.assertIsNotNone(m['sigma_5d'])


class AlarmTextTest(unittest.TestCase):
    def test_build(self):
        result = evaluate_strategy(_full_snapshot())
        subject, body = build_strategy_alarm('贵州茅台', result,
                                              DEFAULT_PARAMS, 'SH000300')
        self.assertIn('贵州茅台', subject)
        self.assertIn('小熊策略', subject)
        self.assertIn('PE', body)
        self.assertIn('回撤', body)
        self.assertIn('SH000300', body)


if __name__ == '__main__':
    unittest.main()
