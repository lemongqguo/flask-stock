"""按股票代码前缀映射市场基准（A/HK/US）的单元测试。"""
import unittest

from models.account_settings import (
    BENCHMARK_CODES,
    resolve_bench_for_stock,
    unique_benches_for_stocks,
)


class TestResolveBenchForStock(unittest.TestCase):
    def test_a_sh(self):
        self.assertEqual(resolve_bench_for_stock('SH600000'), 'SH000300')

    def test_a_sz(self):
        self.assertEqual(resolve_bench_for_stock('SZ002027'), 'SH000300')

    def test_a_sz_gem(self):
        """创业板股票也对标沪深300，不单独配创业板指。"""
        self.assertEqual(resolve_bench_for_stock('SZ300750'), 'SH000300')

    def test_hk(self):
        self.assertEqual(resolve_bench_for_stock('HK00700'), 'HKHSI')

    def test_hk_case_insensitive(self):
        self.assertEqual(resolve_bench_for_stock('hk00700'), 'HKHSI')

    def test_us_dot_prefix(self):
        """雪球上美股指数用 . 开头，标普500符号是 .INX（不是 .SPX）。"""
        self.assertEqual(resolve_bench_for_stock('.AAPL'), '.INX')

    def test_us_raw_ticker(self):
        """无前缀美股代码（如 AAPL）按纯字母形态识别为美股，对标普500。"""
        self.assertEqual(resolve_bench_for_stock('AAPL'), '.INX')

    def test_hk_5digit_db_format(self):
        """
        港股在数据库里不带 HK 前缀，直接存 5 位数字（00700 / 09988）——
        这是你库里的主格式，必须识别为港股对标恒生。
        """
        self.assertEqual(resolve_bench_for_stock('00700'), 'HKHSI')
        self.assertEqual(resolve_bench_for_stock('09988'), 'HKHSI')

    def test_empty_fallback(self):
        self.assertEqual(resolve_bench_for_stock(''), 'SH000300')
        self.assertEqual(resolve_bench_for_stock(None), 'SH000300')

    def test_all_mapped_are_in_whitelist(self):
        """映射函数返回的每个代码都必须在白名单里（雪球 K 线才能拉到）。"""
        samples = ['SH600000', 'SZ002027', 'HK00700', '.AAPL']
        for code in samples:
            self.assertIn(resolve_bench_for_stock(code), BENCHMARK_CODES)


class TestUniqueBenches(unittest.TestCase):
    def test_dedup_across_codes(self):
        codes = ['SH600000', 'SH601318', 'SZ002027']
        self.assertEqual(unique_benches_for_stocks(codes), {'SH000300'})

    def test_mixed_markets(self):
        codes = ['SH600000', 'HK00700', '.AAPL']
        self.assertEqual(
            unique_benches_for_stocks(codes),
            {'SH000300', 'HKHSI', '.INX'},
        )

    def test_empty_iterable(self):
        self.assertEqual(unique_benches_for_stocks([]), set())
        self.assertEqual(unique_benches_for_stocks(None), set())


if __name__ == '__main__':
    unittest.main()
