# 2026-11-17-security-hardening：CSRF 防护 + 健康检查 + 告警邮件补发 + 行情降级 / AI 告警上下文

**状态**：已合入（待真实环境观察：补发周期一轮 / 降级链路真实切换）　|　**提出日期**：2026-11-17　|　**负责人**：用户 + Agent
**受影响规格**：[001 用户认证](../current/001-user-auth.md)、[004 后台监控服务](../current/004-monitor-service.md)、[007 AI 个股分析](../current/007-ai-analysis.md)

---

## 1. 问题与动机

一次安全与可靠性加固批次，用户指定顺序实施：

1. **第一批 P0-1（T-06）全站无 CSRF 防护**：Flask-WTF 早已在 `requirements.txt` 里但从未启用，
   所有 POST 表单与 fetch 写操作都没有跨站请求伪造防护——已登录用户访问恶意页面即可被冒名下单 / 改阈值。
2. **第一批 P1-1 缺健康检查端点**：容器 / K8s 探针没有可打的只读端点，无法区分"进程活着但数据库连不上 /
   监控线程已死"与真健康；探针也不能要求登录。
3. **第一批 P1-2 告警邮件失败后不补发**：告警状态是「落库 → 发信 → 回写」一次定生死，SMTP 抖一次
   （网络波动 / 限流 / 4xx）这封告警就永久停在 `failed`。价格告警的价值全在时效，事后不会有人去翻历史记录。
4. **第四批 行情源降级 + AI 告警上下文**：雪球 Token 失效 / 限流 / 未配置时，`get_stock_data()` 整轮返回 None，
   价格 / PE / PB / 指标告警判定整体停摆——而东财 / 腾讯公开快照**不需要 Token**；AI 分析则只能引用
   行情 / 估值 / 指标 / K 线四类数据，看不到"系统最近判过什么告警"。

## 2. 变更类型

- [x] **缺陷修复**：CSRF 缺失（T-06）、告警邮件失败即永久丢失
- [x] **新增能力**：`/healthz` 健康检查、告警邮件失败补发、行情源降级链、AI「告警」引用范围

## 3. 旧约定 → 新约定

| 项 | 旧约定 | 新约定 |
| --- | --- | --- |
| CSRF | 无任何防护，POST 表单 / fetch 均无 token | Flask-WTF `CSRFProtect` 全站启用：表单必须带 `csrf_token` 隐藏域，fetch 必须带 `X-CSRFToken` 头（theme.js `csrfHeader()` 统一从 meta 取）；校验失败 400 + 明确提示 |
| 健康检查 | 无端点 | `GET /healthz`：**不要求登录**（豁免全局拦截白名单）；真取连接 `SELECT 1` + 监控线程在跑两项全 ok 才 200，任一异常 503 `degraded`；`MONITOR_ENABLED=0` 不算故障；配了 `HEALTHZ_TOKEN` 时缺 token 按 404 处理（不暴露存在性），`?token=` / `X-Health-Token` 两种带法 |
| 告警邮件 | 发信失败即终态（`failed` 不再动） | 监控线程每 `ALARM_RETRY_INTERVAL`（默认 1800s）扫一轮 `pending`/`failed`：补发主题带【补发】前缀 + 原始告警时间；**成败都计间隔**（防重试风暴）；成功回写 `sent`，`failed` 保持等下一轮，`skipped` **不回写**（保留 pending/failed 原状）；总开关关闭时**一行都不查**（否则回写会把 failed 改成 skipped，重新打开也补不回来）；单轮最多 `ALARM_RETRY_BATCH` 条、窗口 `ALARM_RETRY_WINDOW_HOURS` 小时 |
| 行情源 | 雪球失败 → 返回 None，告警判定停摆 | 雪球四条失败路径（无 Token / 退避中 / 格式异常 / 请求异常）全部接 `utils/quote_fallback.py`：按 `QUOTE_FALLBACK_ORDER`（默认 `tencent,eastmoney`）尝试公开快照；返回与雪球路径**同构** dict（`dividend_yield` / 东财的 52 周高低为 None，下游本就按 None 处理）；**网络异常向上抛**（调用方按源退避 `QUOTE_FALLBACK_BACKOFF_SECONDS`），解析不到返回 None（不退避，防一只坏代码连坐整个源）；每股代码 `QUOTE_FALLBACK_MIN_INTERVAL` 秒内不重复请求 |
| AI 引用范围 | quote / valuation / indicator / kline 四项 | 新增第五项 `alarm`（近 5 条系统告警）：**默认不含**；scope 勾了才查 `StockAlarm.get_by_stock_master_id(limit=5)`，查询失败降级为空列表不阻断分析；提示词渲染「近期系统告警」区域（无记录明说"无记录"）；alarm 是附加项——基础四项齐全时只勾它**不算**「收了窄」；`PROMPT_VERSION` 升至 `ai-007-v2` |

## 4. 影响面

- 涉及模块/文件：
  - `app.py`（CSRFProtect + CSRFError 400 处理器 + `/healthz` + 公开端点白名单）
  - `config.py` / `.env.example`（`ALARM_RETRY_*` 4 项、`HEALTHZ_TOKEN`、`QUOTE_FALLBACK_*` 4 项）
  - `templates/`（6 个模板 13 个 POST 表单补 csrf_token；base/auth 补 meta；alarm_settings / market_turnover 的 fetch 补头）
  - `static/js/theme.js`（`csrfHeader()` helper + refresh_quotes 带头）
  - `models/stock_alarm.py`（`list_unsent()`）、`models/stock_monitor.py`（`_maybe_retry_alarm_mails()` + `_fetch_quote_fallback()` + 4 条失败路径接线 + stats/状态字段）
  - `utils/quote_fallback.py`（**新模块**：东财 / 腾讯实时快照，字段映射经 2026-11-17 真实接口实测）
  - `models/stock_ai.py` / `utils/ai_prompt.py` / `views/ai_analysis.py`（alarm scope）
  - `tests/`（新增 5 个模块 75 例；新增 `run_all.py` 总入口）
- 涉及数据表 / 是否需要迁移：**无表结构变更，无迁移**。
- 是否影响既有数据：不影响。`list_unsent` 只读；补发回写只动 `notify_status`；降级链路只读外部接口。
- 是否需要新增/修改配置：新增 `HEALTHZ_TOKEN`、`ALARM_RETRY_ENABLED`/`INTERVAL`/`WINDOW_HOURS`/`BATCH`、
  `QUOTE_FALLBACK_ENABLED`/`ORDER`/`MIN_INTERVAL`/`BACKOFF_SECONDS`（均有默认值，不配即生效）。

## 5. 实施要点

1. **CSRF 覆盖面**：模板静态契约测试锁死「每个 POST 表单的 csrf_token 数量 == 表单数量」；
   auth.html 是独立页面（不继承 base），meta 标签单独补；`/healthz` 是 GET，不受 CSRF 影响也无需豁免。
2. **healthz 与登录拦截**：`PUBLIC_ENDPOINTS` 白名单加 `healthz`——探针没有会话，要求登录等于没有探针。
3. **补发的"不碰行"原则**：`ALARM_MAIL_ENABLED=0` 时整轮跳过且不查库——若照常查询并把结果回写成
   `skipped`，用户重新打开开关后这些告警也补不回来了。
4. **降级限速两条**：交易时段轮间隔为 0，同一代码可能被多个订单共享——每股代码最小间隔是唯一一道闸；
   按源退避只对网络异常（解析失败不退避）。先置位再请求，失败也占位防并发连打。
5. **AI 告警注入的最小惊讶**：没勾「告警」时上下文连 `alarms` 键都不放，提示词与旧版本完全一致；
   默认范围（`CONFIG_DEFAULTS`）不含 alarm，老用户无感。

## 6. 验证范围与结果

| 验证项 | 方法 | 结果 |
| --- | --- | --- |
| CSRF 模板契约 | 静态断言：表单数 == token 数、meta / helper / fetch 头在位 | 通过（test_csrf_protection 10 例） |
| CSRF 行为 | test client：缺 token 400 / 错 token 400 / 真 token 放行 200 | 通过 |
| /healthz | test client：令牌门（缺/错 404、query/header 200）、db 挂 503、监控停 503、`MONITOR_ENABLED=0` 200 | 通过（test_healthz 8 例） |
| 告警邮件补发 | mock：三态回写 / 间隔闸 / 开关不查库 / 主题与归属人透传 | 通过（test_alarm_mail_retry 16 例） |
| 行情降级（模块） | mock `_http_bytes`：GBK 88 字段解析、东财 ÷100、`-`→None、网络异常上抛、异形代码 | 通过（test_quote_fallback 25 例） |
| 行情降级（监控集成） | mock fetch_quote：无 Token / 退避中 / 异常 / 格式异常四条路径接线、每股间隔、按源退避、解析失败不退避、stats 计数 | 通过 |
| 东财 / 腾讯真实接口 | 真实请求冒烟：腾讯返回含 52 周高低、东财 high/low 为 None（快照无此字段） | 通过 |
| AI 告警上下文 | scope 门控 / dict 与对象兼容 / 5 条截断 / 渲染三态 / 附加项不算受限 / 视图层查询与降级 | 通过（test_ai_alarm_context 16 例） |
| 全量回归 | `tests/run_all.py`（= `unittest discover -s tests -t .`） | 146 例全部通过 |

- 实际验证到的范围：上述全部；降级链路在真实接口验证过取数与字段映射（未在真实雪球故障窗口下观测自动切换）。
- **未验证**的范围：SMTP 真实故障后的补发闭环（mock 覆盖行为，真实发信待环境）；健康检查在容器 / K8s 探针下的实际探测；
  降级链路在真实雪球 Token 失效期间的端到端切换；CSRF 对既有用户已打开页面的影响（旧页面无 token，刷新即可）。

## 7. 合入清单

- [x] 代码已合并
- [x] `../current/001-user-auth.md`（T-06 闭环）、`../current/004-monitor-service.md`（补发 + 降级）、`../current/007-ai-analysis.md`（alarm 范围）已更新
- [x] `../PROGRESS.md` 模块进度与缺陷台账已更新（T-06 闭环）
- [x] `../PROJECT_WIKI.md` 配置表 / 路由表 / 模块说明已同步
- [x] `.env.example` 已补 9 个新环境变量
- [x] 本目录已移入 `../archive/changes/`（待真实环境观察后）
