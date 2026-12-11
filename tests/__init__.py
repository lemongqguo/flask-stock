# -*- coding: utf-8 -*-
"""单元测试包。"""
"""
虚拟环境位置：/opt/src/flask-stock/stockvenv/bin/activate
测试总入口：发现并运行 tests/ 下全部用例（标准库 unittest，无第三方依赖）。

运行：
    /opt/src/flask-stock/stockvenv/bin/python tests/run_all.py          # 全量
    /opt/src/flask-stock/stockvenv/bin/python tests/run_all.py -v       # 逐条输出

等价于 `python -m unittest discover -s tests -t .`；单独跑某一模块：
    /opt/src/flask-stock/stockvenv/bin/python -m unittest tests.test_quote_fallback -v
"""