# -*- coding: utf-8 -*-
"""
行情源降级链（2026-11-17，第四批）：代码转换 / 字段解析 / 监控侧集成。

运行：python -m unittest tests.test_quote_fallback -v

约定（字段映射经真实接口实测对齐）：
- 返回与雪球路径**同构** dict：{current, pe_ttm, pb, dividend_yield, name, high52w, low52w}；
- **网络异常向上抛**（调用方据此对单源退避）；接口正常但解析不到数据返回 None；
- 东财整数放大字段 ÷100（f43/f164/f167），腾讯 '-' 表示无值；
- 东财快照没有 52 周高低，腾讯有——默认顺序 tencent,eastmoney 优先能凑齐的。

mock 只打 `_http_bytes` 与 `quote_fallback.fetch_quote`，不打真实接口。
"""
import json
import types
import unittest
import urllib.error
from unittest import mock

from models.stock_monitor import StockMonitor
from utils import quote_fallback


def _tencent_payload(fields=None):
    """拼一份腾讯 GBK 响应：默认 88 字段，名称/现价/PE/52周高低/PB 有值。"""
    parts = [''] * 88
    parts[quote_fallback.TX_NAME] = '浦发银行'
    parts[quote_fallback.TX_PRICE] = '10.81'
    parts[quote_fallback.TX_PE] = '5.23'
    parts[quote_fallback.TX_HIGH52W] = '12.50'
    parts[quote_fallback.TX_LOW52W] = '9.80'
    parts[quote_fallback.TX_PB] = '0.55'
    for index, value in (fields or {}).items():
        parts[index] = value
    return ('v_sh600000="' + '~'.join(parts) + '";').encode('gbk')


def _eastmoney_payload(rc=0, data=None):
    if data is None:
        data = {'f43': '1081', 'f58': '浦发银行', 'f164': '523', 'f167': '55'}
    return json.dumps({'rc': rc, 'data': data}).encode('utf-8')


def _monitor(**overrides):
    config = {
        'ALARM_COOLDOWN_SECONDS': 14400,
        'XUEQIU_NOTICE_INTERVAL': 600,
        'QUOTE_FALLBACK_ENABLED': True,
        'QUOTE_FALLBACK_ORDER': 'tencent,eastmoney',
        'QUOTE_FALLBACK_MIN_INTERVAL': 30.0,
        'QUOTE_FALLBACK_BACKOFF_SECONDS': 300,
    }
    config.update(overrides)
    return StockMonitor(config=types.SimpleNamespace(**config))


class CodeConvertTest(unittest.TestCase):
    """代码形态：两位市场前缀 + 6 位数字，形态不对一律空串不猜。"""

    def test_tencent_valid(self):
        self.assertEqual(quote_fallback.to_tencent_code('SH600000'), 'sh600000')
        self.assertEqual(quote_fallback.to_tencent_code('SZ002027'), 'sz002027')
        self.assertEqual(quote_fallback.to_tencent_code('BJ430047'), 'bj430047')

    def test_eastmoney_valid(self):
        self.assertEqual(quote_fallback.to_eastmoney_secid('SH600000'), '1.600000')
        self.assertEqual(quote_fallback.to_eastmoney_secid('SZ002027'), '0.002027')
        self.assertEqual(quote_fallback.to_eastmoney_secid('BJ430047'), '0.430047')
        # 大小写不敏感
        self.assertEqual(quote_fallback.to_eastmoney_secid('sh600000'), '1.600000')

    def test_invalid_shapes(self):
        for code in ('SH60', '600000', 'SH6000000', 'SH60000a', 'XX600000', '', None, 600000):
            self.assertEqual(quote_fallback.to_tencent_code(code), '', code)
            self.assertEqual(quote_fallback.to_eastmoney_secid(code), '', code)


class FieldParseTest(unittest.TestCase):
    """字段还原：东财 ÷100、腾讯 '-' → None、单字段缺失不冒充 0。"""

    def test_scale(self):
        self.assertEqual(quote_fallback._scale(1081), 10.81)
        self.assertEqual(quote_fallback._scale('523'), 5.23)
        self.assertIsNone(quote_fallback._scale(None))
        self.assertIsNone(quote_fallback._scale('-'))
        self.assertIsNone(quote_fallback._scale('abc'))

    def test_plain(self):
        self.assertEqual(quote_fallback._plain('10.81'), 10.81)
        self.assertIsNone(quote_fallback._plain('-'))    # 亏损股 PE 就是 '-'
        self.assertIsNone(quote_fallback._plain(''))
        self.assertIsNone(quote_fallback._plain('abc'))
        self.assertIsNone(quote_fallback._plain(None))

    def test_assemble_requires_name_or_price(self):
        row = quote_fallback._assemble('浦发银行', 10.81, 5.2, 0.55, 12.5, 9.8)
        self.assertEqual(row, {'current': 10.81, 'pe_ttm': 5.2, 'pb': 0.55,
                               'dividend_yield': None, 'name': '浦发银行',
                               'high52w': 12.5, 'low52w': 9.8})
        # 公开快照都没有股息率：留 None，不让下游误用
        self.assertIsNone(row['dividend_yield'])
        # 名称与现价都拿不到才判 None；只有名称时 current 留 None
        self.assertIsNone(quote_fallback._assemble('', None, None, None))
        self.assertIsNone(quote_fallback._assemble(None, None, None, None))
        self.assertEqual(quote_fallback._assemble('平安银行', None, None, None)['current'], None)


class FetchTencentTest(unittest.TestCase):

    def test_parses_gbk_payload(self):
        with mock.patch.object(quote_fallback, '_http_bytes',
                               return_value=_tencent_payload()) as http:
            row = quote_fallback.fetch_tencent('SH600000')
        self.assertEqual(row['name'], '浦发银行')
        self.assertEqual(row['current'], 10.81)
        self.assertEqual(row['pe_ttm'], 5.23)
        self.assertEqual(row['pb'], 0.55)
        self.assertEqual(row['high52w'], 12.5)
        self.assertEqual(row['low52w'], 9.8)
        self.assertTrue(http.call_args[0][0].endswith('q=sh600000'))

    def test_short_payload_returns_none(self):
        # 字段数不足 = 返回被截断 / 不是行情响应，判失败不退避
        with mock.patch.object(quote_fallback, '_http_bytes',
                               return_value='v_sh600000="1~2~3";'.encode('gbk')):
            self.assertIsNone(quote_fallback.fetch_tencent('SH600000'))

    def test_bad_code_skips_http(self):
        with mock.patch.object(quote_fallback, '_http_bytes') as http:
            self.assertIsNone(quote_fallback.fetch_tencent('SH60'))
        http.assert_not_called()

    def test_network_error_propagates(self):
        # 网络异常必须向上抛：调用方据此对单源退避
        with mock.patch.object(quote_fallback, '_http_bytes',
                               side_effect=urllib.error.URLError('timeout')):
            with self.assertRaises(urllib.error.URLError):
                quote_fallback.fetch_tencent('SH600000')


class FetchEastmoneyTest(unittest.TestCase):

    def test_parses_payload_with_scaling(self):
        with mock.patch.object(quote_fallback, '_http_bytes',
                               return_value=_eastmoney_payload()) as http:
            row = quote_fallback.fetch_eastmoney('SH600000')
        self.assertEqual(row['name'], '浦发银行')
        self.assertEqual(row['current'], 10.81)   # f43 ×100 → ÷100
        self.assertEqual(row['pe_ttm'], 5.23)     # f164 ×100 → ÷100
        self.assertEqual(row['pb'], 0.55)         # f167 ×100 → ÷100
        # 东财快照没有 52 周高低：留 None，指标类告警按既有约定不参与判定
        self.assertIsNone(row['high52w'])
        self.assertIsNone(row['low52w'])
        self.assertTrue(http.call_args[0][0].endswith('secid=1.600000'))

    def test_nonzero_rc_returns_none(self):
        with mock.patch.object(quote_fallback, '_http_bytes',
                               return_value=_eastmoney_payload(rc=1)):
            self.assertIsNone(quote_fallback.fetch_eastmoney('SH600000'))

    def test_empty_data_returns_none(self):
        with mock.patch.object(quote_fallback, '_http_bytes',
                               return_value=_eastmoney_payload(data={})):
            self.assertIsNone(quote_fallback.fetch_eastmoney('SH600000'))

    def test_network_error_propagates(self):
        with mock.patch.object(quote_fallback, '_http_bytes',
                               side_effect=urllib.error.URLError('timeout')):
            with self.assertRaises(urllib.error.URLError):
                quote_fallback.fetch_eastmoney('SH600000')


class FetchQuoteDispatchTest(unittest.TestCase):

    def test_unknown_source_returns_none(self):
        self.assertIsNone(quote_fallback.fetch_quote('sina', 'SH600000'))

    def test_dispatch_to_fetcher(self):
        # _FETCHERS 持有函数直接引用：打桩必须换 dict，不能只 patch 模块属性
        fetcher = mock.Mock(return_value={'current': 1})
        with mock.patch.object(quote_fallback, '_FETCHERS', {'tencent': fetcher}):
            quote_fallback.fetch_quote('tencent', 'SH600000')
        fetcher.assert_called_once_with('SH600000')


class MonitorFallbackIntegrationTest(unittest.TestCase):
    """监控侧集成：雪球四条失败路径都接降级；限速两条（每股间隔 + 按源退避）。"""

    QUOTE = {'current': 10.81, 'pe_ttm': 5.23, 'pb': 0.55,
             'dividend_yield': None, 'name': '浦发银行',
             'high52w': 12.5, 'low52w': 9.8}

    def test_no_token_falls_back(self):
        monitor = _monitor()
        with mock.patch('models.stock_monitor.XueqiuToken') as module_token, \
                mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                           return_value=self.QUOTE) as fetch:
            module_token.TOKEN = ''
            data = monitor.get_stock_data('SH600000')
        self.assertEqual(data['current'], 10.81)
        fetch.assert_called_once_with('tencent', 'SH600000')

    def test_xueqiu_exception_falls_back(self):
        monitor = _monitor()
        with mock.patch('models.stock_monitor.XueqiuToken') as module_token, \
                mock.patch.object(monitor, '_sleep', return_value=False), \
                mock.patch('models.stock_monitor.ball.quote_detail',
                           side_effect=RuntimeError('429')), \
                mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                           return_value=self.QUOTE) as fetch:
            module_token.TOKEN = 'fake-token'
            data = monitor.get_stock_data('SH600000')
        self.assertEqual(data['current'], 10.81)
        fetch.assert_called_once_with('tencent', 'SH600000')

    def test_min_interval_blocks_second_call(self):
        # 交易时段轮间隔为 0，同一代码可能被多个订单共享：每股间隔是唯一的闸
        monitor = _monitor()
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        return_value=self.QUOTE):
            first = monitor._fetch_quote_fallback('SH600000')
            second = monitor._fetch_quote_fallback('SH600000')
        self.assertIsNotNone(first)
        self.assertIsNone(second)

    def test_network_error_backoffs_source_and_switches(self):
        monitor = _monitor()
        calls = []

        def fake_fetch(source, code):
            calls.append(source)
            if source == 'tencent':
                raise urllib.error.URLError('timeout')
            return self.QUOTE

        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        side_effect=fake_fetch):
            data = monitor._fetch_quote_fallback('SH600000')
        self.assertEqual(data['current'], 10.81)
        self.assertEqual(calls, ['tencent', 'eastmoney'])   # 首源挂了自动换源
        self.assertEqual(monitor.stats['errors'], 1)
        # 退避期内再取：tencent 被跳过，直接走 eastmoney
        monitor._fallback_last_at.pop('SH600000', None)
        calls.clear()
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        side_effect=fake_fetch):
            monitor._fetch_quote_fallback('SH600000')
        self.assertEqual(calls, ['eastmoney'])

    def test_parse_failure_does_not_backoff(self):
        # 一只坏代码不能把整个源关掉 5 分钟（连坐其他正常标的）
        monitor = _monitor()
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        return_value=None):
            data = monitor._fetch_quote_fallback('SH600000')
        self.assertIsNone(data)
        self.assertEqual(monitor._fallback_backoff, {})
        self.assertEqual(monitor.stats['errors'], 0)

    def test_disabled_switch(self):
        monitor = _monitor(QUOTE_FALLBACK_ENABLED=False)
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        return_value=self.QUOTE) as fetch:
            data = monitor._fetch_quote_fallback('SH600000')
        self.assertIsNone(data)
        fetch.assert_not_called()

    def test_success_counts_stats(self):
        monitor = _monitor()
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        return_value=self.QUOTE):
            monitor._fetch_quote_fallback('SH600000')
        self.assertEqual(monitor.stats['quote_fallback'], 1)

    def test_custom_order(self):
        monitor = _monitor(QUOTE_FALLBACK_ORDER='eastmoney')
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        return_value=self.QUOTE) as fetch:
            monitor._fetch_quote_fallback('SH600000')
        fetch.assert_called_once_with('eastmoney', 'SH600000')

    def test_unknown_source_ignored(self):
        monitor = _monitor(QUOTE_FALLBACK_ORDER='sina,tencent')
        with mock.patch('models.stock_monitor.quote_fallback.fetch_quote',
                        return_value=self.QUOTE) as fetch:
            monitor._fetch_quote_fallback('SH600000')
        fetch.assert_called_once_with('tencent', 'SH600000')


if __name__ == '__main__':
    unittest.main()
