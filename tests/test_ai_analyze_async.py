# -*- coding: utf-8 -*-
"""
AI「生成分析」异步化契约（2026-11-17，007）：模板钩子 + JS 接线 + 服务端 JSON 分流。

运行：python -m unittest tests.test_ai_analyze_async -v

背景：整页 POST 干等 AI 响应（推理型模型 1~3 分钟）时浏览器只有标签页转圈，
失败回跳还会丢掉用户刚改的参数。现在点「生成分析」走 fetch 异步提交
（X-Requested-With: fetch），服务端返回 JSON：成功回跳报告页、失败行内提示。

分三部分：
- **静态契约**（不连库不起 app）：按钮保留原生 formaction（无 JS 渐进增强）、
  空态卡片内「思考中」状态槽 / 行内错误槽、theme.js 的 initAiAnalyze 接线、CSS 的 [hidden] 兜底；
- **行为契约**（test client）：fetch 头在→JSON（400 参数错 / 502 上游错 /
  200 成功带 redirect），fetch 头不在→原有 flash + 302 回跳一行不变；
  JSON 失败**不落 flash**（错误行内展示，不污染后续页面）。

CSRF 校验由 tests/test_csrf_protection.py 专门覆盖，本类在 setUp 里可逆关闭
（WTF_CSRF_ENABLED 在 before_request 里请求时读取，import 后改配置生效）。
app 导入时把 init_database 打成桩：跑测试不该对开发库真跑建表迁移。
"""
import unittest
from contextlib import contextmanager
from unittest import mock

ANALYZE_URL = '/stock/ai/analyze'


def _read(*parts):
    import os
    root = os.path.join(os.path.dirname(__file__), '..')
    with open(os.path.join(root, *parts), encoding='utf-8') as f:
        return f.read()


class AsyncTemplateContractTest(unittest.TestCase):
    """静态契约：按钮渐进增强钩子 / 浮层 / 错误槽 / JS / CSS。"""

    def test_button_keeps_native_fallback(self):
        # 无 JS 时按钮必须仍是原生 formaction 整页提交（渐进增强，不能只留 fetch 一条路）
        html = _read('templates', 'ai_analysis.html')
        self.assertIn('formaction="{{ url_for(\'ai.analyze\') }}"', html)
        self.assertIn('data-ai-analyze', html)

    def test_thinking_slot_and_error_slot_present(self):
        html = _read('templates', 'ai_analysis.html')
        # 「思考中」就放在空态卡片里：空闲文案与思考态两个钩子都要在
        self.assertIn('id="ai-empty-idle"', html)
        self.assertIn('id="ai-thinking"', html)
        self.assertIn('data-ai-analyze-error-text', html)
        # 锁死"不挡页面"：不许退回全屏浮层（position:fixed 遮罩会挡住导航，
        # 分析期间用户无法切换其它页面）
        self.assertNotIn('ai-analyzing', html)

    def test_theme_js_wires_async(self):
        js = _read('static', 'js', 'theme.js')
        self.assertIn('function initAiAnalyze()', js)
        self.assertIn('initAiAnalyze();', js)                      # DOMContentLoaded 注册
        self.assertIn("'X-Requested-With': 'fetch'", js)           # 服务端 JSON 分流的开关
        self.assertIn('csrfHeader()', js)                          # CSRF 头（T-06）
        self.assertIn('event.submitter', js)                       # 只异步化「生成分析」
        self.assertIn("getElementById('ai-thinking')", js)        # 「思考中」显隐
        self.assertIn("getElementById('ai-empty-idle')", js)      # 空闲文案显隐

    def test_css_hides_slots_by_default(self):
        # hidden 属性 + display 规则双保险：CSS 里 display:flex 会盖掉 UA 的 [hidden]
        css = _read('static', 'css', 'theme.css')
        self.assertIn('.ai-thinking {', css)
        self.assertIn('.ai-thinking[hidden] { display: none; }', css)
        self.assertIn('.ai-analyze-error[hidden] { display: none; }', css)
        self.assertIn('@keyframes ai-dot-pulse', css)              # 腾讯式点阵呼吸动画
        # 锁死"不挡页面"：不许有 position:fixed 全屏遮罩
        self.assertNotIn('.ai-analyzing {', css)


class AnalyzeAsyncBehaviorTest(unittest.TestCase):
    """行为契约：fetch 头在→JSON，不在→原有 flash + 回跳。"""

    @classmethod
    def setUpClass(cls):
        # bootstrap_database 在 import 时执行：打桩避免测试对开发库真跑建表迁移
        with mock.patch('database.init_database', return_value=True):
            import app as app_module
        cls.app_module = app_module
        cls.app_module.app.config['TESTING'] = True

    def setUp(self):
        self.client = self.app_module.app.test_client()
        # 本类只验证 JSON 分流；CSRF 行为由 test_csrf_protection 覆盖。
        # before_request 在请求时读 WTF_CSRF_ENABLED，故运行时可逆关闭、不污染其他测试类。
        self._csrf_enabled = self.app_module.app.config.get('WTF_CSRF_ENABLED')
        self.app_module.app.config['WTF_CSRF_ENABLED'] = False
        with self.client.session_transaction() as sess:
            sess['user_id'] = 1

    def tearDown(self):
        self.app_module.app.config['WTF_CSRF_ENABLED'] = self._csrf_enabled

    @contextmanager
    def _ok_ai(self):
        """一路绿灯打到落库：config / 就绪 / 选型 / 上下文 / 调用 / 解析 / 落库全桩。"""
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'temperature': 0.6, 'max_tokens': 1200,
                'monthly_limit': 0, 'scope': ['quote', 'valuation', 'indicator', 'kline'],
                'model': 'qwen3.5-plus', 'dimensions': 'valuation'}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis._selection',
                           return_value=('qwen3.5-plus', ['valuation'], '')), \
                mock.patch('views.ai_analysis._usage', return_value={
                    'used': 0, 'limit': 0, 'remaining': None, 'unlimited': True}), \
                mock.patch('views.ai_analysis._load_context',
                           return_value=({'stock_name': '贵州茅台'}, {
                               'stock_name': '贵州茅台', 'stock_code': 'SH600519'})), \
                mock.patch('views.ai_analysis.ai_client.call_ai', return_value={
                    'ok': True, 'status': 'ok', 'text': '{}', 'tokens': 42,
                    'model': 'qwen3.5-plus', 'error': ''}), \
                mock.patch('views.ai_analysis.parse_report', return_value={
                    'verdict': '买入', 'confidence': 72, 'summary': 's', 'points': [],
                    'supports': [], 'risks': [], 'disclaimer': 'd', 'raw': '{}',
                    'parsed': True}), \
                mock.patch('views.ai_analysis.StockAiReport.create', return_value=7):
            yield

    @contextmanager
    def _ai_fails(self, error='AI 调用超时 timeout=180s model=qwen3.5-plus'):
        """上游（模型网关）失败：复现线上 ReadTimeout 后的返回结构。"""
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'temperature': 0.6, 'max_tokens': 1200,
                'monthly_limit': 0, 'scope': ['quote', 'valuation', 'indicator', 'kline'],
                'model': 'qwen3.5-plus', 'dimensions': 'valuation'}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis._selection',
                           return_value=('qwen3.5-plus', ['valuation'], '')), \
                mock.patch('views.ai_analysis._usage', return_value={
                    'used': 0, 'limit': 0, 'remaining': None, 'unlimited': True}), \
                mock.patch('views.ai_analysis._load_context',
                           return_value=({'stock_name': '贵州茅台'}, {
                               'stock_name': '贵州茅台', 'stock_code': 'SH600519'})), \
                mock.patch('views.ai_analysis.ai_client.call_ai', return_value={
                    'ok': False, 'status': 'timeout', 'text': '', 'tokens': 0,
                    'model': 'qwen3.5-plus', 'error': error}):
            yield

    def _flashes(self):
        with self.client.session_transaction() as sess:
            return sess.get('_flashes') or []

    # ---- fetch 异步路径：JSON ----

    def test_json_validation_error(self):
        response = self.client.post(ANALYZE_URL, data={},
                                    headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 400)
        payload = response.get_json()
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['error'], '请先选择标的')
        self.assertEqual(self._flashes(), [], 'JSON 失败不应落 flash（错误行内展示）')

    def test_json_not_ready(self):
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'monthly_limit': 0, 'scope': []}), \
                mock.patch('views.ai_analysis.ai_client.is_ready',
                           return_value=(False, 'AI 分析未启用')):
            response = self.client.post(ANALYZE_URL, data={'stock_id': '1'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['error'], 'AI 分析未启用')

    def test_json_stock_missing(self):
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'monthly_limit': 0, 'scope': []}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis._selection',
                           return_value=('qwen3.5-plus', ['valuation'], '')), \
                mock.patch('views.ai_analysis._usage', return_value={
                    'used': 0, 'limit': 0, 'remaining': None, 'unlimited': True}), \
                mock.patch('views.ai_analysis._load_context', return_value=(None, None)):
            response = self.client.post(ANALYZE_URL, data={'stock_id': '1'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['error'], '标的不存在或已被删除')

    def test_json_ai_failure_502(self):
        with self._ai_fails():
            response = self.client.post(ANALYZE_URL, data={'stock_id': '1'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 502)
        payload = response.get_json()
        self.assertFalse(payload['ok'])
        self.assertIn('分析失败：', payload['error'])
        self.assertEqual(self._flashes(), [], 'JSON 失败不应落 flash（错误行内展示）')

    def test_json_success(self):
        with self._ok_ai():
            response = self.client.post(ANALYZE_URL, data={'stock_id': '1'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['ok'])
        self.assertIn('report_id=7', payload['redirect'])
        self.assertEqual(payload['verdict'], '买入')
        self.assertEqual(payload['tokens'], 42)
        # 成功 flash 照常入会话：前端 window.location 落地报告页时原样展示
        messages = [m for _cat, m in self._flashes()]
        self.assertTrue(any('分析完成' in m for m in messages), messages)

    # ---- 无 fetch 头（无 JS / 渐进增强）：原有行为一行不变 ----

    def test_plain_post_keeps_flash_redirect(self):
        response = self.client.post(ANALYZE_URL, data={})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/stock/ai/', response.headers.get('Location', ''))
        categories = [cat for cat, _m in self._flashes()]
        self.assertIn('error', categories)

    def test_plain_post_failure_flashes(self):
        with self._ai_fails():
            response = self.client.post(ANALYZE_URL, data={'stock_id': '1'})
        self.assertEqual(response.status_code, 302)
        messages = [m for _cat, m in self._flashes()]
        self.assertTrue(any('分析失败' in m for m in messages), messages)

    def test_plain_post_success_redirects(self):
        with self._ok_ai():
            response = self.client.post(ANALYZE_URL, data={'stock_id': '1'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('report_id=7', response.headers.get('Location', ''))


if __name__ == '__main__':
    unittest.main()
