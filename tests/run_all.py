# -*- coding: utf-8 -*-
"""
虚拟环境位置：/opt/src/flask-stock/stockvenv/bin/activate
测试总入口：发现并运行 tests/ 下全部用例（标准库 unittest，无第三方依赖）。

运行：
    /opt/src/flask-stock/stockvenv/bin/python tests/run_all.py          # 全量
    /opt/src/flask-stock/stockvenv/bin/python tests/run_all.py -v       # 逐条输出

等价于 `python -m unittest discover -s tests -t .`；单独跑某一模块：
    /opt/src/flask-stock/stockvenv/bin/python -m unittest tests.test_quote_fallback -v
"""
import os
import sys
import unittest

# 保证以项目根为工作目录时 `tests.xxx` 可导入（与 discover -t . 一致）
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))


def main():
    verbosity = 2 if '-v' in sys.argv else 1
    loader = unittest.TestLoader()
    suite = loader.discover(os.path.dirname(os.path.abspath(__file__)), top_level_dir=os.getcwd())
    result = unittest.TextTestRunner(verbosity=verbosity).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())
