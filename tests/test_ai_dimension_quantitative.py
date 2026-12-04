# -*- coding: utf-8 -*-
"""
AI 分析维度「量化角度」契约（2026-11-17，007）：白名单 / 描述 / 图标 / 提示词注入。

运行：python -m unittest tests.test_ai_dimension_quantitative -v

背景：用户要求分析维度新增「量化角度」。它是**综合维度**——不抓新数据，而是把估值偏离、
5/20 日涨跌、52 周位置、相对强弱这几个已有字段加权成可比较的评分（依据数据全部来自
`build_context()` 已组装的上下文，符合 007 §3.3「每个维度都必须有本地数据支撑」硬约束）。

本模块锁四件事：
- `DIMENSIONS` / `DIMENSION_DESCS` / `DIM_ICONS` 三张表的键集合始终对齐（未来再加维度
  忘了补描述或图标，这里会红）；
- `parse_dimensions()` 接受新键、仍忽略非法键；
- 提示词把「量化角度」当中文标签注入，每个维度至少一条结论的约束不变。
不连库不起 app（纯函数 + 文件读取）。
"""
import os
import unittest

from models.stock_ai import DIMENSIONS, DIMENSION_DESCS, parse_dimensions
from utils.ai_prompt import build_messages


def _read(*parts):
    root = os.path.join(os.path.dirname(__file__), '..')
    with open(os.path.join(root, *parts), encoding='utf-8') as f:
        return f.read()


class QuantitativeDimensionContractTest(unittest.TestCase):

    def test_dimension_registered(self):
        # 键、标签、位置：放在 position 之后 risk 之前（原始数据 → 加工 → 综合 → 风险）
        self.assertIn('quantitative', DIMENSIONS)
        self.assertEqual(DIMENSIONS['quantitative'], '量化角度')
        self.assertEqual(list(DIMENSIONS).index('quantitative'),
                         list(DIMENSIONS).index('position') + 1)

    def test_descs_cover_all_dimensions(self):
        # 能力卡片（未选标的空态）按 DIMENSION_DESCS 渲染：少一个键就有一张卡没描述
        self.assertEqual(set(DIMENSION_DESCS), set(DIMENSIONS))
        self.assertIn('多因子', DIMENSION_DESCS['quantitative'])

    def test_parse_dimensions_accepts_new_key(self):
        self.assertEqual(parse_dimensions('quantitative'), ['quantitative'])
        # 与其它维度可组合；非法段仍被忽略；全空回退默认（= 全部维度，含新维度）
        self.assertEqual(parse_dimensions('valuation,quantitative,bogus'),
                         ['valuation', 'quantitative'])
        self.assertEqual(parse_dimensions(None), list(DIMENSIONS))
        self.assertIn('quantitative', parse_dimensions([]))

    def test_icons_cover_all_dimensions(self):
        # 视图的能力卡片图标必须覆盖每个维度，且用的 symbol 真的在 sprite 里
        from views.ai_analysis import DIM_ICONS
        missing = set(DIMENSIONS) - set(DIM_ICONS)
        self.assertEqual(missing, set(), f'维度缺图标：{missing}')
        self.assertEqual(DIM_ICONS['quantitative'], 'i-chart')
        sprite = _read('static', 'js', 'theme.js')
        self.assertIn(f'<symbol id="{DIM_ICONS["quantitative"]}"', sprite)

    def test_prompt_injects_label(self):
        # 维度以中文标签注入提示词；空 context 也能安全组装（build_messages 全走 .get）
        messages = build_messages({}, ['量化角度'])
        user = messages[-1]['content']
        self.assertIn('本次要求的分析维度：量化角度', user)
        self.assertIn('每个维度至少给一条结论', user)


if __name__ == '__main__':
    unittest.main()
