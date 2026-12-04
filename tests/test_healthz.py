# -*- coding: utf-8 -*-
"""
/healthz 健康检查端点（2026-11-17，P1-1）：容器 / K8s 探针契约。

运行：python -m unittest tests.test_healthz -v

覆盖四条约定：
- **公开**：不要求登录（探针没有会话），也不被 CSRF 拦截（GET 只读）；
- **可选令牌**：配置 HEALTHZ_TOKEN 时缺 token 按 404 处理（不暴露存在性），
  ?token= 与 X-Health-Token 头两种带法都认；
- **真查库**：db 项是真取连接执行 SELECT 1，连不上即 503；
- **监控判定**：线程在跑 ok；停了且 MONITOR_ENABLED=1 记 503；
  MONITOR_ENABLED=0（单实例关监控的部署约定）不算故障。

app 导入时把 init_database 打成桩：跑测试不该对开发库真跑建表迁移。
"""
import json
import unittest
from unittest import mock


class _FakeCursor:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, *args):
        pass

    def fetchone(self):
        return (1,)


class _FakeConnection:
    def cursor(self):
        return _FakeCursor()

    def close(self):
        pass


class HealthzTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        with mock.patch('database.init_database', return_value=True):
            import app as app_module
        cls.app_module = app_module
        cls.app_module.app.config['TESTING'] = True
        cls.client = app_module.app.test_client()

    def _get(self, path='/healthz'):
        return self.client.get(path)

    # ---------------- 令牌门 ----------------

    def test_token_gate_missing(self):
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', 'sekret'), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()), \
                mock.patch.object(self.app_module.monitor, 'is_running', True):
            response = self._get()
        # 未授权探测看不到端点存在性：按 404 处理，而不是 401/403
        self.assertEqual(response.status_code, 404)

    def test_token_gate_query_param(self):
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', 'sekret'), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()), \
                mock.patch.object(self.app_module.monitor, 'is_running', True):
            response = self._get('/healthz?token=sekret')
        self.assertEqual(response.status_code, 200)

    def test_token_gate_header(self):
        # 头带法：test client 的 get 不自动带头，需显式传
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', 'sekret'), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()), \
                mock.patch.object(self.app_module.monitor, 'is_running', True):
            response = self.client.get('/healthz', headers={'X-Health-Token': 'sekret'})
        self.assertEqual(response.status_code, 200)

    def test_token_gate_wrong_token(self):
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', 'sekret'), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()), \
                mock.patch.object(self.app_module.monitor, 'is_running', True):
            response = self._get('/healthz?token=nope')
        self.assertEqual(response.status_code, 404)

    # ---------------- 健康判定 ----------------

    def test_all_ok(self):
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', ''), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()) as conn, \
                mock.patch.object(self.app_module.monitor, 'is_running', True):
            response = self._get()
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.get_data(as_text=True))
        self.assertEqual(payload['status'], 'ok')
        self.assertTrue(payload['checks']['db']['ok'])
        self.assertTrue(payload['checks']['monitor']['ok'])
        self.assertIn('updated_at', payload)
        conn.assert_called_once()

    def test_db_unreachable(self):
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', ''), \
                mock.patch.object(self.app_module, 'get_connection',
                                  side_effect=RuntimeError('pool exhausted')), \
                mock.patch.object(self.app_module.monitor, 'is_running', True):
            response = self._get()
        self.assertEqual(response.status_code, 503)
        payload = json.loads(response.get_data(as_text=True))
        self.assertEqual(payload['status'], 'degraded')
        self.assertFalse(payload['checks']['db']['ok'])
        self.assertTrue(payload['checks']['monitor']['ok'])

    def test_monitor_stopped_is_degraded(self):
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', ''), \
                mock.patch.object(self.app_module.Config, 'MONITOR_ENABLED', True), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()), \
                mock.patch.object(self.app_module.monitor, 'is_running', False):
            response = self._get()
        self.assertEqual(response.status_code, 503)
        payload = json.loads(response.get_data(as_text=True))
        self.assertFalse(payload['checks']['monitor']['ok'])
        self.assertEqual(payload['checks']['monitor']['detail'], 'stopped')

    def test_monitor_disabled_is_ok(self):
        # 部署约定：单实例关监控（MONITOR_ENABLED=0）不是故障，探针不该误报
        with mock.patch.object(self.app_module.Config, 'HEALTHZ_TOKEN', ''), \
                mock.patch.object(self.app_module.Config, 'MONITOR_ENABLED', False), \
                mock.patch.object(self.app_module, 'get_connection', return_value=_FakeConnection()), \
                mock.patch.object(self.app_module.monitor, 'is_running', False):
            response = self._get()
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.get_data(as_text=True))
        self.assertTrue(payload['checks']['monitor']['ok'])


if __name__ == '__main__':
    unittest.main()
