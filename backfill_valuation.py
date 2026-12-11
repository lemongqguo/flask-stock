#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
估值历史回补脚本（010 估值+超跌双层选股策略）。

背景：`stock_valuation_history` 从零开始每日累积，不足 250 个交易日（约 1 年）
估值组整组判 False——冷启动期策略不会命中。本脚本用雪球 K 线（自带每日
pe / pb / pcf / market_capital 序列）一次性回补历史，让估值组立刻可用。

运行（用项目 venv 的 python）：
    /opt/src/flask-stock/stockvenv/bin/python backfill_valuation.py            # 回补全部标的
    /opt/src/flask-stock/stockvenv/bin/python backfill_valuation.py --code SH600519
    /opt/src/flask-stock/stockvenv/bin/python backfill_valuation.py --days 500 --sleep 2

行为约定：
- 回补范围默认**全部标的**（含 inactive：历史估值对策略回测也有意义）；--code 只补单只；
- 同一股票代码被多个用户持有时**只拉一次雪球**、写多份订单行（按代码去重）；
- 写入是幂等 upsert（同一天重复执行只更新值）；NULL 值不覆盖已有值（COALESCE 语义）；
- 逐股之间 sleep（默认 1s），避免触发雪球限流；单只失败不中断整批；
- 依赖环境变量 XUEQIU_TOKEN（与监控线程同一个 Token）。

监控线程已内置自动回补队列（VAL_AUTO_BACKFILL_*）：新增 active 代码会被异步补历史，
本脚本保留用于手动全量回补、指定单只回补，或冷启动时的一次性补齐。
"""
import argparse
import logging
import sys
import time


logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s %(levelname)s [%(name)s] %(message)s')
logger = logging.getLogger('backfill_valuation')

DEFAULT_DAYS = 750   # 约 3 年交易日，远超 250 日分位门槛
DEFAULT_SLEEP = 1.0


def main():
    parser = argparse.ArgumentParser(description='回补 stock_valuation_history 历史估值')
    parser.add_argument('--days', type=int, default=DEFAULT_DAYS,
                        help=f'回补窗口（交易日，默认 {DEFAULT_DAYS}）')
    parser.add_argument('--code', type=str, default=None,
                        help='只回补指定代码（如 SH600519）；缺省回补全部标的')
    parser.add_argument('--sleep', type=float, default=DEFAULT_SLEEP,
                        help=f'逐股之间的休眠秒数（默认 {DEFAULT_SLEEP}），防雪球限流')
    args = parser.parse_args()
    args.sleep = max(0.0, args.sleep)  # 负数会让 time.sleep 抛 ValueError 中断整批回补

    # 以下导入放在 main 里：argparse 先行，--help 不需要数据库/雪球环境
    from config import XueqiuToken
    from database import init_database
    from models.base import BaseModel
    from models.stock_valuation import StockValuationHistory

    if not XueqiuToken.TOKEN:
        logger.error('未配置雪球 Token（环境变量 XUEQIU_TOKEN），无法回补')
        return 1

    # 幂等的表结构检查（补 pcf / market_capital 列等存量迁移），失败不阻断——
    # 缺列会在写入时报错并被逐股记录
    try:
        init_database()
    except Exception:
        logger.exception('数据库结构检查失败，继续尝试回补')

    # 1) 收集要回补的标的：code -> [stock_master_id, ...]（按代码去重）
    if args.code:
        code_filter = args.code.strip().upper()
        where = "WHERE stock_code = %s"
        params = (code_filter,)
    else:
        where, params = "", ()
    rows = BaseModel.execute_query(
        f"SELECT id, stock_code, stock_name FROM stock_master {where}", params)
    if not rows:
        logger.warning('没有可回补的标的（stock_master 为空%s）',
                       f'，代码 {args.code}' if args.code else '')
        return 0

    code_to_ids = {}
    for row in rows:
        code_to_ids.setdefault(row['stock_code'], []).append((row['id'], row['stock_name']))
    logger.info('待回补：共 %s 个订单 / %s 个不同代码', len(rows), len(code_to_ids))

    # 2) 逐代码：拉一次雪球，写多份订单行（与自动回补共用 backfill_code）
    total_saved = failed = 0
    for index, code in enumerate(code_to_ids.keys(), start=1):
        try:
            fetched, targets, saved = StockValuationHistory.backfill_code(
                code, days=args.days)
        except Exception:
            logger.exception('拉取雪球 K 线失败 stock=%s（跳过，继续下一只）', code)
            failed += 1
            time.sleep(args.sleep)
            continue

        total_saved += saved
        logger.info('[%s/%s] %s 回补完成：拉到 %s 行，写入 %s 行（%s 份订单）',
                    index, len(code_to_ids), code, fetched, saved, targets)

        if index < len(code_to_ids):
            time.sleep(args.sleep)

    logger.info('回补结束：共写入 %s 行，失败 %s 只；下次监控轮次起估值组按新历史判定',
                total_saved, failed)
    return 0 if not failed else 2


if __name__ == '__main__':
    sys.exit(main())
