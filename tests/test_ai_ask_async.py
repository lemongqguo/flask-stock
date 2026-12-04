# -*- coding: utf-8 -*-
"""
AI「追问」异步化契约（2026-11-17，007）：模板钩子 + JS 接线 + 服务端 JSON 分流。

运行：python -m unittest tests.test_ai_ask_async -v

背景：用户反馈追问「点了没反应」。实测服务端路由正常，真相有两个叠加：
① 追问此前**没有**像「生成分析」那样异步化——点发送是原生整页 POST，
   浏览器标签页卡住等 AI 响应（推理型模型 1~3 分钟，本机网关甚至 ReadTimeout 180s），
   期间没有任何即时反馈，观感就是「没反应」；
② api.agicto.cn 的 qwen3.5-plus 当日连续两次 ReadTimeout，等满也只是失败回跳。

本模块锁三件事：
- **静态契约**（不连库不起 app）：composer 里「思考中」状态槽 / 行内错误槽、
  theme.js initAskComposer 的 fetch 接线（Enter 与点击统一走 requestSubmit(sendBtn)，
  密钥面板两个 formaction=/stock/ai/test 的按钮不被拦截）、CSS 的 [hidden] 兜底；
- **行为契约**（test client）：fetch 头在→JSON（400 参数错 / 502 上游错 /
  200 成功带 redirect），fetch 头不在→原有 flash + 302 回跳一行不变；
- JSON 失败**不落 flash**（错误行内展示，输入框里刚写的问题不丢）。

CSRF 校验由 tests/test_csrf_protection.py 专门覆盖，本类在 setUp 里可逆关闭。
app 导入时把 init_database 打成桩：跑测试不该对开发库真跑建表迁移。
"""
import unittest
from contextlib import contextmanager
from unittest import mock

ASK_URL = '/stock/ai/ask'


def _read(*parts):
    import os
    root = os.path.join(os.path.dirname(__file__), '..')
    with open(os.path.join(root, *parts), encoding='utf-8') as f:
        return f.read()


class AskAsyncTemplateContractTest(unittest.TestCase):
    """静态契约：composer 钩子 / JS 接线 / CSS。"""

    def test_ask_box_keeps_native_fallback(self):
        # 无 JS 时 form 必须仍是原生 method/action 整页提交（渐进增强）
        html = _read('templates', 'ai_analysis.html')
        self.assertIn('<form class="ask-box" method="POST" action="{{ url_for(\'ai.ask\') }}"', html)
        self.assertIn('name="question"', html)

    def test_thinking_slot_and_error_slot_present(self):
        html = _read('templates', 'ai_analysis.html')
        # 「思考中」放在 composer 的 hint 行里：不挡页面，等待期间可切换其它页面
        self.assertIn('id="ai-ask-thinking"', html)
        self.assertIn('id="ai-ask-error"', html)
        self.assertIn('data-ai-ask-error-text', html)

    def test_pending_question_slot_present(self):
        html = _read('templates', 'ai_analysis.html')
        # 发送中的问题要进入上方报告卡片，而不是继续留在输入框里
        self.assertIn('id="ai-pending-ask"', html)
        self.assertIn('data-ai-pending-question', html)
        self.assertIn('正在生成回答…', html)

    def test_ask_form_owns_submit_once(self):
        html = _read('templates', 'ai_analysis.html')
        ask_form = next(line for line in html.splitlines() if 'class="ask-box"' in line)
        # 通用 data-submit-once 会先把发送键置灰，令异步监听器的 disabled 判断提前返回
        self.assertNotIn('data-submit-once', ask_form)

    def test_theme_js_wires_async(self):
        js = _read('static', 'js', 'theme.js')
        self.assertIn('function initAskComposer()', js)
        self.assertIn('initAskComposer();', js)                     # DOMContentLoaded 注册
        self.assertIn("'X-Requested-With': 'fetch'", js)            # 服务端 JSON 分流的开关
        self.assertIn('csrfHeader()', js)                           # CSRF 头（T-06）
        self.assertIn('event.submitter !== sendBtn', js)            # 只异步化「发送追问」
        self.assertIn('box.requestSubmit(sendBtn)', js)             # Enter 与点击同路
        self.assertIn("getElementById('ai-ask-thinking')", js)      # 「思考中」显隐
        self.assertIn("getElementById('ai-ask-error')", js)         # 行内错误槽
        self.assertIn('const body = new FormData(box);', js)        # 清空输入框前先取表单
        self.assertIn('pendingQuestion.textContent = question;', js)
        self.assertIn('pendingCard.hidden = false', js)
        self.assertIn("input.value = ''", js)                       # 发送后立即清空输入框
        self.assertIn('restoreQuestion(rawQuestion,', js)            # 失败后把原文收回输入框

    def test_css_hides_thinking_by_default(self):
        # hidden 属性 + display 规则双保险：inline-flex 会盖掉 UA 的 [hidden]
        css = _read('static', 'css', 'theme.css')
        self.assertIn('.ask-thinking {', css)
        self.assertIn('.ask-thinking[hidden] { display: none; }', css)
        self.assertIn('.ai-analyze-error[hidden] { display: none; }', css)
        self.assertIn('.ai-pending-ask[hidden] { display: none; }', css)


class AskAsyncBehaviorTest(unittest.TestCase):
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
    def _ok_ask(self):
        """一路绿灯打到落库：config / 就绪 / 选型 / 额度 / 上一轮分析 / 上下文 / 调用 / 落库全桩。"""
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'temperature': 0.6, 'max_tokens': 1200,
                'monthly_limit': 0, 'scope': ['quote', 'valuation'],
                'model': 'qwen3.5-plus', 'dimensions': 'valuation'}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis._selection',
                           return_value=('qwen3.5-plus', ['valuation'], '')), \
                mock.patch('views.ai_analysis._usage', return_value={
                    'used': 0, 'limit': 0, 'remaining': None, 'unlimited': True}), \
                mock.patch('views.ai_analysis.StockAiReport.latest_analysis',
                           return_value={'id': 5, 'content': {'summary': '上一轮分析'}}), \
                mock.patch('views.ai_analysis._load_context',
                           return_value=({'stock_name': '贵州茅台'}, {
                               'stock_name': '贵州茅台', 'stock_code': 'SH600519'})), \
                mock.patch('views.ai_analysis.ai_client.call_ai', return_value={
                    'ok': True, 'status': 'ok', 'text': '可以分批加仓。', 'tokens': 88,
                    'model': 'qwen3.5-plus', 'error': ''}), \
                mock.patch('views.ai_analysis.StockAiReport.create', return_value=7):
            yield

    @contextmanager
    def _ask_fails(self, error='AI 调用超时 timeout=180s model=qwen3.5-plus'):
        """上游（模型网关）失败：复现线上 ReadTimeout 后的返回结构。"""
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'temperature': 0.6, 'max_tokens': 1200,
                'monthly_limit': 0, 'scope': ['quote', 'valuation'],
                'model': 'qwen3.5-plus', 'dimensions': 'valuation'}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis._selection',
                           return_value=('qwen3.5-plus', ['valuation'], '')), \
                mock.patch('views.ai_analysis._usage', return_value={
                    'used': 0, 'limit': 0, 'remaining': None, 'unlimited': True}), \
                mock.patch('views.ai_analysis.StockAiReport.latest_analysis',
                           return_value={'id': 5, 'content': {'summary': '上一轮分析'}}), \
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

    def test_json_empty_question(self):
        response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '  '},
                                    headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 400)
        payload = response.get_json()
        self.assertFalse(payload['ok'])
        self.assertEqual(payload['error'], '追问内容不能为空')
        self.assertEqual(self._flashes(), [], 'JSON 失败不应落 flash（错误行内展示）')

    def test_json_no_previous_analysis(self):
        # 没有上一轮正式分析时追问必然失败：提示先生成分析，而不是让模型凭空答
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'monthly_limit': 0, 'scope': []}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis.StockAiReport.latest_analysis', return_value=None):
            response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '能加仓吗'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()['error'], '请先生成一次分析，再进行追问')

    def test_json_ai_failure_502(self):
        with self._ask_fails():
            response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '能加仓吗'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 502)
        payload = response.get_json()
        self.assertFalse(payload['ok'])
        self.assertIn('追问失败：', payload['error'])
        self.assertEqual(self._flashes(), [], 'JSON 失败不应落 flash（错误行内展示）')

    def test_json_success(self):
        with self._ok_ask():
            response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '能加仓吗'},
                                        headers={'X-Requested-With': 'fetch'})
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['ok'])
        # 前端 window.location 落定到这一条问答记录（report_id 定位，不回退到正式分析）
        self.assertIn('report_id=7', payload['redirect'])
        # 成功 flash 照常入会话：整页落地时原样展示
        messages = [m for _cat, m in self._flashes()]
        self.assertTrue(any('追问完成' in m for m in messages), messages)

    # ---- 无 fetch 头（无 JS / 渐进增强）：原有行为一行不变 ----

    def test_plain_post_empty_question_flashes(self):
        response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': ''})
        self.assertEqual(response.status_code, 302)
        self.assertIn('/stock/ai/', response.headers.get('Location', ''))
        categories = [cat for cat, _m in self._flashes()]
        self.assertIn('error', categories)

    def test_plain_post_failure_flashes(self):
        with self._ask_fails():
            response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '能加仓吗'})
        self.assertEqual(response.status_code, 302)
        messages = [m for _cat, m in self._flashes()]
        self.assertTrue(any('追问失败' in m for m in messages), messages)

    def test_plain_post_success_redirects(self):
        with self._ok_ask():
            response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '能加仓吗'})
        self.assertEqual(response.status_code, 302)
        self.assertIn('report_id=7', response.headers.get('Location', ''))

    # ---- 多轮：上一轮分析之后的问答要按顺序回放给模型 ----

    def test_ask_replays_recent_turns(self):
        captured = {}

        def fake_call(messages, **kwargs):
            captured['messages'] = messages
            return {'ok': True, 'status': 'ok', 'text': '两到三批。', 'tokens': 66,
                    'model': 'qwen3.5-plus', 'error': ''}

        previous = {'id': 5, 'created_at': '2026-11-17 10:00:00',
                    'content': {'summary': '上一轮分析'}}
        history_rows = [
            {'content': {'question': '能加仓吗？', 'answer': '可以分批。'}},
            {'content': {'question': '分几批？', 'answer': '两到三批。'}},
        ]
        with mock.patch('views.ai_analysis.StockAiConfig.effective', return_value={
                'enabled': 1, 'temperature': 0.3, 'max_tokens': 1200,
                'monthly_limit': 0, 'scope': ['quote'], 'model': 'qwen3.5-plus',
                'dimensions': 'valuation'}), \
                mock.patch('views.ai_analysis.ai_client.is_ready', return_value=(True, '')), \
                mock.patch('views.ai_analysis._selection',
                           return_value=('qwen3.5-plus', ['valuation'], '')), \
                mock.patch('views.ai_analysis._usage', return_value={
                    'used': 0, 'limit': 0, 'remaining': None, 'unlimited': True}), \
                mock.patch('views.ai_analysis.StockAiReport.latest_analysis',
                           return_value=previous), \
                mock.patch('views.ai_analysis.StockAiReport.list_followups_after',
                           return_value=history_rows), \
                mock.patch('views.ai_analysis._load_context',
                           return_value=({'stock_name': '贵州茅台'}, {
                               'stock_name': '贵州茅台', 'data_age_days': 0})), \
                mock.patch('views.ai_analysis.ai_client.call_ai', side_effect=fake_call), \
                mock.patch('views.ai_analysis.StockAiReport.create', return_value=8):
            response = self.client.post(ASK_URL, data={'stock_id': '43', 'question': '每批多少？'},
                                        headers={'X-Requested-With': 'fetch'})

        self.assertEqual(response.status_code, 200)
        messages = captured['messages']
        self.assertEqual([m['role'] for m in messages],
                         ['system', 'user', 'assistant', 'user', 'assistant', 'user'])
        self.assertEqual(messages[1]['content'], '能加仓吗？')
        self.assertEqual(messages[4]['content'], '两到三批。')
        self.assertEqual(messages[-1]['content'], '每批多少？')
        self.assertIn('上文', [m for _c, m in self._flashes()][0])

    def test_ask_skips_history_without_timestamp(self):
        # 上一轮没有 created_at：不猜顺序，退化为单轮（不把旧问答混进来）
        history_rows = [{'content': {'question': '旧问题', 'answer': '旧回答'}}]
        with mock.patch('views.ai_analysis.StockAiReport.list_followups_after',
                        return_value=history_rows) as followups, \
                self._ok_ask():
            self.client.post(ASK_URL, data={'stock_id': '43', 'question': '能加仓吗'})
        followups.assert_not_called()


if __name__ == '__main__':
    unittest.main()
