# -*- coding: utf-8 -*-
"""
行情源降级链（第四批）：雪球不可用时按配置顺序降级到东财 / 腾讯实时快照。

为什么需要：价格 / PE / PB / 指标告警全部依赖 `StockMonitor.get_stock_data()` 的返回值。
雪球 Token 失效 / 限流 / 未配置时，原来整轮直接返回 None——告警判定整体停摆，
而东财 / 腾讯的公开行情接口**不需要 Token**，字段经 2026-11-17 实测对齐：

- 东财 `push2.eastmoney.com/api/qt/stock/get`：secid `1.600000`(沪) / `0.000001`(深)，
  f43=现价×100、f58=名称、f164=PE(TTM)×100、f167=PB×100；**没有 52 周高低与股息率**；
- 腾讯 `qt.gtimg.cn/q=sh600000`（GBK、`~` 分隔、88 字段）：[1]=名称、[3]=现价、
  [39]=PE(TTM)、[46]=PB、**[67]=52 周高、[68]=52 周低**；
  ⚠️ [41]/[42] 是**当日**最高/最低（与 [33]/[34] 同值），**不是** 52 周高低——
  早期版本误用这两个字段，把「当日振幅」当成「52 周区间」写进 stock_indicator，
  导致回撤 / 52 周新低判定全错（2026-12-09 实测更正）。
  `to_tencent_code` 只放行 SH/SZ/BJ，故港股 / 美股进不了腾讯降级路径。

因此默认顺序 `tencent,eastmoney`：腾讯能凑齐指标监控（006）要的 52 周高低，
东财兜底——东财缺 52 周高低时指标类按既有约定不参与判定，价格 / 估值告警不受影响。

约定：
- 返回与雪球路径**同构**的 dict：{current, pe_ttm, pb, dividend_yield, name, high52w, low52w}，
  取不到的字段给 None（下游 `_check_indicators` / `_persist_quote` 本来就按 None 处理）；
- **网络异常向上抛**（调用方 `StockMonitor` 据此对单源退避）；接口正常但解析不到数据
  返回 None（不抛——一只代码的问题不该把整个源拖进退避）；
- urllib 标准库实现，无新依赖、无需 Token（与 `utils/turnover_source.py` 一致）。
"""
import json
import logging
import urllib.request

logger = logging.getLogger(__name__)

EASTMONEY_QUOTE_URL = (
    "https://push2.eastmoney.com/api/qt/stock/get"
    "?fields=f43,f57,f58,f164,f167&secid="
)
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="

# 腾讯 GBK 文本的字段下标（2026-12-09 实测复核，A 股 88 字段）
#
# ⚠️ 52 周高低是 [67]/[68]，**不是** [41]/[42]——后者是**当日**最高/最低
# （与 [33]/[34] 同值）。早期版本误用 [41]/[42]，把「当日振幅」当成「52 周区间」
# 写进 stock_indicator，导致 52 周新低 / 回撤判定全错（2026-12-08 实测：
# 宁德时代被写成 high52w=205.0，而真实 52 周高约 467）。
# 复核方式：取 8 只 A 股与雪球源当轮输出的 52 周高低逐一对齐，[67]/[68] 全部吻合。
#
# 另：北交所（BJ）返回 87 字段且 [67]/[68] 为空 → 52 周高低取不到，按 None 处理
# （指标类告警按既有约定不参与判定），而不是写成 0.00。
TX_NAME, TX_PRICE, TX_PE, TX_HIGH52W, TX_LOW52W, TX_PB = 1, 3, 39, 67, 68, 46
# 腾讯字段数下限：短于这个数说明返回被截断 / 不是行情响应，直接判失败。
# 保持 60 不变——它是「这份响应是不是行情」的判据，与「有没有 52 周字段」是两件事：
# 若因 52 周字段缺失就整份丢弃，价格 / 估值告警会跟着失效，
# 与本模块「取不到的字段给 None，价格/估值告警不受影响」的约定相悖。
# 52 周字段用边界安全取值（下标越界 → None），不靠这个下限兜底。
TX_MIN_FIELDS = 60

# 合法源名与日志展示名
SOURCES = ('tencent', 'eastmoney')
SOURCE_LABELS = {'tencent': '腾讯', 'eastmoney': '东财'}


def to_tencent_code(stock_code):
    """SH600000 → sh600000；SZ002027 → sz002027；BJ430047 → bj430047。

    只接受「两位市场前缀（SH/SZ/BJ）+ 6 位数字」（A 股代码的实际形态，与库内真实数据
    一致，也与 `to_eastmoney_secid` 同一把尺子）；形态不对返回空串（调用方判失败），不猜。
    """
    code = str(stock_code or '').strip().upper()
    if len(code) != 8 or not code[2:].isdigit() or code[:2] not in ('SH', 'SZ', 'BJ'):
        return ''
    return code[:2].lower() + code[2:]


def to_eastmoney_secid(stock_code):
    """SH600000 → 1.600000（沪）；SZ002027 → 0.002027（深）；BJ430047 → 0.430047（北）。

    同样只接受「两位市场前缀 + 6 位数字」；深 / 北都是 0 开头（东财 secid 约定）。
    """
    code = str(stock_code or '').strip().upper()
    if len(code) != 8 or not code[2:].isdigit():
        return ''
    market = {'SH': '1', 'SZ': '0', 'BJ': '0'}.get(code[:2])
    if market is None:
        return ''
    return market + '.' + code[2:]


def _http_bytes(url, headers=None, timeout=10):
    request = urllib.request.Request(url, headers=headers or {'User-Agent': 'Mozilla/5.0'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _scale(value, digits=100):
    """东财整数放大字段还原：1081 → 10.81；None / '-' / 不可解析 → None。"""
    if value is None or value in ('', '-'):
        return None
    try:
        return round(float(value) / digits, 4)
    except (TypeError, ValueError):
        return None


def _plain(value):
    """腾讯文本字段转 float：'-' 表示无值（如亏损股 PE），不可解析 → None。"""
    if value is None:
        return None
    text = str(value).strip()
    if text in ('', '-'):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _price_or_none(value):
    """价格类字段转 float：**非正数视为无值**。

    腾讯对拿不到 52 周高低的品种（北交所实测 [67]/[68] 为空，早期版本读到的
    [41]/[42] 则是 '0.00'）会给出 0。0 不是有效价格：写进 high52w/low52w 后，
    `pct_change(price, 0)` 与 `(price - high52w) / high52w` 都会失真，
    回撤 / 52 周新低判定跟着出错。按 None 处理 → 指标类告警不参与判定。
    """
    number = _plain(value)
    if number is None or number <= 0:
        return None
    return number


def _assemble(name, current, pe, pb, high52w=None, low52w=None):
    """统一出口：名称与现价都拿不到才判 None；任何单字段缺失都不冒充 0。"""
    if not name and current is None:
        return None
    return {
        'current': current,
        'pe_ttm': pe,
        'pb': pb,
        # 公开快照都没有股息率（雪球路径可能有）：留 None，不让下游误用
        'dividend_yield': None,
        'name': name or None,
        'high52w': high52w,
        'low52w': low52w,
    }


def _at(parts, index):
    """取腾讯字段；下标越界返回 None（响应被截断时不让整个函数抛 IndexError）。

    52 周字段下标是 67/68，比 `TX_MIN_FIELDS`（60）大，响应被截断时可能取不到。
    取不到就当「该字段没有」，价格 / PE / PB 仍然照常返回。
    """
    if index < 0 or index >= len(parts):
        return None
    return parts[index]


def fetch_tencent(stock_code):
    """腾讯实时快照 → 同构 dict；解析不到返回 None，网络异常向上抛。"""
    code = to_tencent_code(stock_code)
    if not code:
        return None
    raw = _http_bytes(TENCENT_QUOTE_URL + code).decode('gbk', errors='replace')
    parts = raw.split('~')
    if len(parts) < TX_MIN_FIELDS:
        logger.warning('腾讯行情返回字段数不足（%s）stock=%s', len(parts), stock_code)
        return None
    return _assemble(
        name=parts[TX_NAME].strip(),
        current=_plain(parts[TX_PRICE]),
        pe=_plain(parts[TX_PE]),
        pb=_plain(parts[TX_PB]),
        high52w=_price_or_none(_at(parts, TX_HIGH52W)),
        low52w=_price_or_none(_at(parts, TX_LOW52W)),
    )


def fetch_eastmoney(stock_code):
    """东财实时快照 → 同构 dict；解析不到返回 None，网络异常向上抛。"""
    secid = to_eastmoney_secid(stock_code)
    if not secid:
        return None
    payload = json.loads(_http_bytes(
        EASTMONEY_QUOTE_URL + secid,
        {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://quote.eastmoney.com/'},
    ).decode('utf-8'))
    data = payload.get('data') or {}
    if payload.get('rc') != 0 or not data:
        logger.warning('东财行情返回异常 rc=%s stock=%s', payload.get('rc'), stock_code)
        return None
    return _assemble(
        name=(data.get('f58') or '').strip(),
        current=_scale(data.get('f43')),
        pe=_scale(data.get('f164')),
        pb=_scale(data.get('f167')),
        # 东财快照没有 52 周高低：指标类告警自动不参与判定（006 既有约定）
    )


_FETCHERS = {'tencent': fetch_tencent, 'eastmoney': fetch_eastmoney}


def fetch_quote(source, stock_code):
    """按源名取快照；未知源名返回 None。**网络异常向上抛**（调用方对单源退避）。"""
    fetcher = _FETCHERS.get(str(source or '').strip().lower())
    if fetcher is None:
        logger.warning('未知降级行情源：%r', source)
        return None
    return fetcher(stock_code)
