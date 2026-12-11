# -*- coding: utf-8 -*-
"""
全站 CSRF 防护契约（2026-11-17，T-06 / P0-1）：模板补齐 + Flask-WTF 行为。

运行：python -m unittest tests.test_csrf_protection -v

分两部分：
- **静态契约**（不连库不起 app）：每个 POST 表单都必须带 csrf_token 隐藏域，
  fetch 写操作必须带 X-CSRFToken 头——新增模板漏带时这里先红；
- **行为契约**（test client）：缺 token / 错 token 一律 400，带真 token 放行；
  /healthz 作为公开只读端点不要求登录。

app 导入时把 init_database 打成桩：跑测试不该对开发库真跑建表迁移。
"""
import os
import re
import unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), '..')

# 带 POST 表单的模板 → 期望的 csrf_token 隐藏域数量（漏一个这里就红）
FORM_TEMPLATES = {
    'account.html': 2,            # 个人资料 / 修改密码
    'ai_analysis.html': 2,        # 提问框 / 参数保存
    'alarm_settings.html': 4,     # 价格 / PE / PB / 指标 四个 tab
    'auth.html': 2,               # 登录 / 注册
    'indicator_list.html': 1,     # 单标的阈值弹窗（fetch 提交，但保留 csrf 隐藏域兜底）
    'stock_order_form.html': 1,   # 新建 + 编辑共用
    'stock_order_list.html': 2,   # 启用停用 / 删除
}


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding='utf-8') as f:
        return f.read()


class CsrfTemplateContractTest(unittest.TestCase):
    """静态契约：表单隐藏域 / meta 标签 / fetch 头，锁死 CSRF 覆盖面。"""

    def test_every_post_form_has_token(self):
        for name, expected in FORM_TEMPLATES.items():
            html = _read('templates', name)
            forms = html.count('method="POST"')
            tokens = html.count('name="csrf_token"')
            self.assertEqual(forms, expected, '%s POST 表单数量变了，请同步更新本测试' % name)
            self.assertEqual(tokens, forms,
                             '%s 有 %s 个 POST 表单但只有 %s 个 csrf_token 隐藏域'
                             % (name, forms, tokens))

    def test_meta_tag_in_base_and_auth(self):
        # base 覆盖全部登录后页面；auth 是独立页面（不继承 base），必须各自带
        for name in ('base.html', 'auth.html'):
            html = _read('templates', name)
            self.assertIn('<meta name="csrf-token" content="{{ csrf_token() }}">', html)

    def test_theme_js_carries_header(self):
        # theme.js 的统一 helper：所有 POST fetch 经它带 X-CSRFToken
        js = _read('static', 'js', 'theme.js')
        self.assertIn('function csrfHeader()', js)
        self.assertIn("'X-CSRFToken'", js)
        self.assertIn('csrfHeader()', js)

    def test_template_fetch_posts_carry_header(self):
        # 告警设置 save-all 与看板手动同步是模板内联的 fetch POST，也要带
        self.assertIn('csrfHeader()', _read('templates', 'alarm_settings.html'))
        self.assertIn("'X-CSRFToken'", _read('templates', 'market_turnover.html'))

    def test_app_enables_csrf_protect(self):
        # CSRFProtect 必须真挂在 app 上（依赖在 requirements 里但曾从未启用）
        source = _read('app.py')
        self.assertIn('CSRFProtect(app)', source)
        self.assertIn('from flask_wtf.csrf import', source)


class CsrfBehaviorTest(unittest.TestCase):
    """行为契约：缺 / 错 token 400，真 token 放行，healthz 不要求登录。"""

    @classmethod
    def setUpClass(cls):
        # bootstrap_database 在 import 时执行：打桩避免测试对开发库真跑建表迁移
        with mock.patch('database.init_database', return_value=True):
            import app as app_module
        cls.app_module = app_module
        cls.app_module.app.config['TESTING'] = True

    def setUp(self):
        self.client = self.app_module.app.test_client()

    def _login_page_token(self):
        response = self.client.get('/login')
        self.assertEqual(response.status_code, 200)
        matched = re.search(r'name="csrf_token" value="([^"]+)"',
                            response.get_data(as_text=True))
        self.assertIsNotNone(matched, '登录页未渲染 csrf_token 隐藏域')
        return matched.group(1)

    def test_missing_token_rejected(self):
        response = self.client.post('/login', data={'username': 'a', 'password': 'b'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('CSRF', response.get_data(as_text=True))

    def test_wrong_token_rejected(self):
        response = self.client.post('/login', data={
            'username': 'a', 'password': 'b', 'csrf_token': 'forged-token'})
        self.assertEqual(response.status_code, 400)

    def test_valid_token_passes(self):
        # 真 token + 不存在的用户：认证失败重渲染 200——说明请求已穿过 CSRF 层
        token = self._login_page_token()
        with mock.patch('views.auth.User.authenticate', return_value=None):
            response = self.client.post('/login', data={
                'username': 'nobody', 'password': 'x', 'csrf_token': token})
        self.assertEqual(response.status_code, 200)

    def test_healthz_not_blocked_by_login(self):
        # 探针没有会话：/healthz 必须豁免全局登录拦截（返回健康状态而非 302）
        with mock.patch.object(self.app_module, 'get_connection',
                               side_effect=RuntimeError('no db in test')):
            response = self.client.get('/healthz')
        self.assertEqual(response.status_code, 503)

    def test_other_pages_still_require_login(self):
        # CSRF 不能顺手把登录拦截打掉：未会话访问业务页仍回登录页
        response = self.client.get('/stock/')
        self.assertEqual(response.status_code, 302)
        self.assertIn('/login', response.headers.get('Location', ''))


if __name__ == '__main__':
    unittest.main()
