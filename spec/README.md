# spec/ 规格目录索引（Index）

> 本文件是本项目**唯一的规格入口**。新人或 Agent 从这里开始，不需要翻历史聊天记录。
> 维护方法见 [Spec.md](./Spec.md)；执行细则见 [rules/README.md](./rules/README.md)。

**最后更新**：2026-11-17　|　**当前基线**：`v1.5.0`　|　**维护状态**：M1~M4 缺陷已闭环；**9 份规格全部已实现**（007 已真实网关验证；006 / 007 页面待人工看观感；009 已真实库 + 真实数据源验证，CSV 导入待用户指令），**2026-11-12 新增 009 市场成交额（同日按用户模板看板改版）；2026-11-13 成交额增量同步 + 监控自动同步（默认 3h）+ 走势图分量线与轴下图例 + 图例点击隐藏；2026-11-17 安全与可靠性加固（全站 CSRF 闭环 T-06 + /healthz 健康检查 + 告警邮件失败补发 + 行情源降级链 + AI 告警上下文，全量 146 例通过）；同日「生成分析」异步化（空态卡片「思考中...」+ 失败行内提示 + AI_TIMEOUT 调 180，全量 158 例通过）；同日分析维度新增「量化角度」（第六维度：估值偏离 + 涨跌 + 52 周位置 + 相对强弱加权综合评分，全量 163 例通过）；同日追问异步化（与生成分析同构：composer 内「思考中」点阵 + 失败行内提示不丢输入，全量 174 例通过）**，见 [PROGRESS.md](./PROGRESS.md)

---

## 1. 项目一句话

Flask Stock 是一个 Flask + MySQL 的股票订单监控系统：维护股票订单与三档建仓/卖出阈值，后台线程轮询雪球行情，触发价格/PE/PB 告警并发送邮件，同时采集 K 线并计算 MA5/MA10/MA30 判断金叉/死叉。

**多用户（2026-10-26 起）**：订单归属于各自的账号（`stock_master.user_id`），
普通用户只看自己名下的订单，`role='admin'` 看全量。归属判定统一走 `utils/access.py`，
同一股票代码可被不同用户各持有一条（`UNIQUE(user_id, stock_code)`，见 [ADR-005](./decisions/005-per-user-stock-code-uniqueness.md)）。

---

## 2. 目录职责

`spec/` 下的子目录即"规格目录"的标准分组，命名固定，不得随意新增同级目录：

| 目录 | 职责 | 何时写入 |
| --- | --- | --- |
| [`spec/README.md`](./README.md) | 本索引：当前有效规格入口、状态、已知限制 | 有效约定或状态变化时 |
| [`spec/PROGRESS.md`](./PROGRESS.md) | 开发进度台账：模块进度 + 缺陷/待办，与规格编号双向关联 | 每次需求推进或缺陷状态变化时 |
| [`spec/current/`](./current/) | **当前有效规格**：系统"现在是什么样" | 行为被确认修改并验证后 |
| [`spec/changes/`](./changes/) | **变更记录**：一次变更从提案到合入的全过程 | 一次变更推进过程中 |
| [`spec/decisions/`](./decisions/) | **决策记录（ADR）**：为什么这么选、代价是什么 | 出现重要设计选择时 |
| [`spec/plans/`](./plans/) | **计划**：里程碑、迭代范围、阶段成果 | 排期或范围调整时 |
| [`spec/archive/`](./archive/) | **归档**：已废弃/已被替代的规格与变更 | 变更合入或被替代后 |
| [`spec/rules/`](./rules/) | **持续规则**：本项目的实施规范守则 | 规则本身修订时 |
| [`spec/Spec.md`](./Spec.md) | 维护方法论（本课教材，只读） | 一般不改 |
| [`spec/PROJECT_WIKI.md`](./PROJECT_WIKI.md) | 项目百科：部署、配置、使用指南等背景资料 | 环境/运维信息变化时 |

判断口诀：**"现在是什么样" 看 `current/`，"准备改哪里" 看 `changes/`，"做到哪一步" 看 `PROGRESS.md`，"为什么这么定" 看 `decisions/`。**



spec/
├── README.md        ← 唯一入口：状态/导航/已知限制
├── PROGRESS.md      ← 开发进度台账（与规格双向绑定）
├── Spec.md          ← 方法论（只读保留）
├── PROJECT_WIKI.md  ← 项目百科（保留）
├── rules/           ← 持续规则：实施规范守则
├── current/         ← 当前有效规格 001~009
├── changes/         ← 变更记录（含 _TEMPLATE.md）
├── decisions/       ← 决策记录 ADR-001
├── plans/           ← 计划与路线图 roadmap.md
├── archive/         ← 归档（current/ + changes/）

项目侧配套：`.codebuddy/rules/spec-driven-maintenance.md`（Agent 自动遵循）、
`.env.example`（配置模板）、`tests/`（自动化用例）、`run: python tests/run_all.py`。

---

## 3. 当前有效规格清单

| 编号 | 规格 | 状态 | 主要实现位置 |
| --- | --- | --- | --- |
| 001 | [用户认证](./current/001-user-auth.md) | 已实现 | `views/auth.py`、`models/user.py`、`utils/decorators.py` |
| 002 | [股票订单管理](./current/002-stock-order.md) | 已实现 | `views/stock_orders.py`、`models/base.py` |
| 003 | [告警阈值与告警历史](./current/003-alarm-thresholds.md) | 已实现 | `views/stock_orders.py`、`utils/alarm_rules.py`、`utils/alarm_throttle.py` |
| 004 | [后台监控服务](./current/004-monitor-service.md) | 已实现 | `models/stock_monitor.py`、`utils/trading_time.py`、`utils/mail_sender.py`、`utils/logging_config.py` |
| 005 | [K线采集与均线信号](./current/005-kline-signal.md) | 已实现 | `models/stock_kline.py`、`views/stock_orders.py` |
| 006 | [指标监控](./current/006-stock-indicator.md) | 已实现（批次一 + 二 + **组合触发**） | `models/stock_indicator.py`、`utils/indicator_rules.py`、`models/stock_monitor.py`、`templates/indicator_list.html`、`views/stock_orders.py` |
| 007 | [AI个股分析](./current/007-ai-analysis.md) | 已实现 | `views/ai_analysis.py`、`utils/ai_client.py`、`utils/ai_prompt.py`、`models/stock_ai.py`、`templates/ai_analysis.html` |
| 008 | [前端UI](./current/008-frontend-ui.md) | 已实现 | `templates/`、`static/css/theme.css`、`static/js/theme.js` |
| 009 | [市场成交额](./current/009-market-turnover.md) | 已实现（CSV 历史导入待用户指令） | `utils/turnover_source.py`、`models/market_turnover.py`、`views/market.py`、`templates/market_turnover.html` |

> 已废弃的规格（被上面某份替代）移入 [`spec/archive/`](./archive/)，并在原文件头部标注替代关系。

---

## 4. 进行中的变更

| 变更 | 类型 | 关联规格 | 顺序 |
| --- | --- | --- | --- |
| [2026-10-21 指标监控](./changes/2026-10-21-stock-indicator.md) | 新增能力 | [006](./current/006-stock-indicator.md) | 1（**批次一 + 二已交付**，待真实环境验证） |
| [2026-10-21 AI 个股分析](./archive/changes/2026-10-21-ai-analysis.md) | 新增能力 | [007](./current/007-ai-analysis.md) | 2（**已交付并在真实网关验证完毕，已归档**；`AI_API_STYLE=responses｜chat` 两种风格均实测通过） |
| [2026-10-22 AI 页改版](./changes/2026-10-22-ai-analysis-ui.md) | 新增能力 + 修复 | [007](./current/007-ai-analysis.md) / [008](./current/008-frontend-ui.md) | 2（**已交付**：三栏 + 搜索 + 模型选择 + 分析维度；待人工确认观感） |
| [2026-10-22 订单列表 AI 快捷入口](./changes/2026-10-22-list-ai-shortcut.md) | 新增能力 | [007](./current/007-ai-analysis.md) / [008](./current/008-frontend-ui.md) | 2（**已交付**：标的列右端直达 AI 页，不新增列；待人工确认观感） |
| [2026-10-22 AI 页改版二（搜索式工作台）](./changes/2026-10-22-ai-analysis-workspace.md) | 行为变更 + 新增能力 | [007](./current/007-ai-analysis.md) / [008](./current/008-frontend-ui.md) | 2（**已交付**：去全量标的栏 + 服务端搜索；待人工确认观感） |
| [2026-10-22 AI_MODEL 支持清单](./changes/2026-10-22-ai-model-list.md) | 行为变更 | [007](./current/007-ai-analysis.md) | 3（**已交付**：`AI_MODEL` 可按逗号 / 分号填多个，默认取第一项；待人工确认下拉） |
| [2026-10-23 指标告警改「四项同时满足」组合触发](./changes/2026-10-23-indicator-combo.md) | 行为变更 | [006](./current/006-stock-indicator.md)、[003](./current/003-alarm-thresholds.md) | 1（**已交付**：四条由 OR 改 AND，只发一条 combo 告警；待真实环境验证） |
| [2026-10-23 指标页 AI 快捷入口](./changes/2026-10-23-indicator-ai-shortcut.md) | 新增能力 | [006](./current/006-stock-indicator.md)、[007](./current/007-ai-analysis.md)、[008](./current/008-frontend-ui.md) | 1（**已交付**：每行标的右端直达 AI 页，不新增列；待人工确认观感） |
| [2026-10-23 指标页分页 + AI 入口换配色](./changes/2026-10-23-indicator-pagination.md) | 新增能力 | [006](./current/006-stock-indicator.md)、[008](./current/008-frontend-ui.md) | 1（**已交付**：默认每页 10 条；AI 入口改信息蓝；待人工确认观感） |
| [2026-10-23 收盘后照常采集](./changes/2026-10-23-offhours-collection.md) | 行为变更 | [004](./current/004-monitor-service.md)、[006](./current/006-stock-indicator.md)、[003](./current/003-alarm-thresholds.md) | 1（**已交付**：非交易时段由停采改慢采；待观察真实收盘后日志） |
| [2026-10-27 gunicorn 部署适配（含日志打到终端）](./changes/2026-10-27-gunicorn-deployment.md) | 技术重构 + 行为变更 | [004](./current/004-monitor-service.md) | 1（**已交付**：`gunicorn.conf.py` 单进程 gthread + `prepare_runtime()`；待真实环境跑一轮完整交易日） |
| [2026-11-12 市场成交额](./changes/2026-11-12-market-turnover.md) | 新增能力 | [009](./current/009-market-turnover.md)、[008](./current/008-frontend-ui.md) | 1（**已合入**：新表 + 东财/腾讯双源 + 行情页 + 两个 CLI，真实验证 25/25 通过；待 CSV 导入执行 + 页面观感人工确认后归档） |
| [2026-11-12 市场成交额看板改版](./changes/2026-11-12-market-turnover-dashboard.md) | 行为变更 | [009](./current/009-market-turnover.md)、[008](./current/008-frontend-ui.md) | 1（**已合入**：按用户模板移植 hero + 自绘 canvas + 六档区间 + 缩放/平移/悬停 + 60s 自动刷新，真实浏览器 9 项验证；待人工确认观感后与首变更一起归档） |
| [2026-11-12 壳层布局反馈](./changes/2026-11-12-shell-toggles-fullbleed-market.md) | 行为变更 | [008](./current/008-frontend-ui.md)、[009](./current/009-market-turnover.md) | 1（**已合入**：四组折叠控件同步 + 看板全宽平铺 / 图表撑满；三宽度实测全过；待人工确认观感后归档） |
| [2026-11-13 成交额增量同步 + 自动同步](./changes/2026-11-13-turnover-incremental-auto-sync.md) | 行为变更 + 新增能力 | [009](./current/009-market-turnover.md)、[004](./current/004-monitor-service.md) | 1（**已合入**：库非空增量 / 库空全量 / `--full` 校准 + 监控 3h 自动同步；61/61 用例通过；待真实环境观察 3h 周期后归档） |
| [2026-11-13 成交额走势图分量线 + 轴下图例](./changes/2026-11-13-turnover-chart-component-lines.md) | 行为变更 | [009](./current/009-market-turnover.md) | 1（**已合入**：沪/深/北三条分量细线 + x 轴下四项图例；67/67 用例通过 + 浏览器 7 项实测；待人工确认观感后归档） |
| [2026-11-13 成交额图例点击隐藏](./changes/2026-11-13-turnover-legend-toggle.md) | 行为变更 | [009](./current/009-market-turnover.md) | 1（**已合入**：图例 button 点击隐藏/显示 + 可见系列定标 + 全隐藏兜底；71/71 用例 + Node 运行时 7 项；待人工确认观感后归档） |
| [2026-11-17 安全与可靠性加固](./changes/2026-11-17-security-hardening.md) | 缺陷修复 + 新增能力 | [001](./current/001-user-auth.md)、[004](./current/004-monitor-service.md)、[007](./current/007-ai-analysis.md) | 1（**已合入**：全站 CSRF（T-06 闭环）+ /healthz + 告警邮件失败补发 + 行情源降级链 + AI 告警上下文；146/146 用例通过；待真实环境观察：补发周期一轮 / 降级链路真实切换 / 健康探针实际探测） |
| [2026-11-17 「生成分析」异步化](./changes/2026-11-17-ai-analyze-async.md) | 缺陷修复 + 行为变更 | [007](./current/007-ai-analysis.md)、[008](./current/008-frontend-ui.md) | 1（**已合入**：`.env` `AI_TIMEOUT` 60→180（推理型模型读超时）+ fetch 异步提交 + 空态卡片内「思考中...」点阵动画（不挡页面，分析期间可切换其它页面）+ 失败行内提示不丢参数 + 无 JS 渐进增强；158/158 用例通过；待真实环境观察一次完整异步分析） |
| [2026-11-17 维度新增「量化角度」](./changes/2026-11-17-ai-dimension-quantitative.md) | 新增能力 | [007](./current/007-ai-analysis.md) | 1（**已合入**：第六分析维度 `quantitative`（多因子综合评分：估值偏离 + 涨跌 + 52 周位置 + 相对强弱加权，**不引入新数据源**，守住 §3.3 硬约束）；`DIMENSION_DESCS` / `DIM_ICONS`（复用 `i-chart`）同步补齐，模板复选框与提示词注入零改动自动生效；老用户存过的维度配置不自动多出新键；163/163 用例通过；待真实环境观察一次勾选分析） |
| [2026-11-17 追问异步化](./changes/2026-11-17-ai-ask-async.md) | 缺陷修复 + 行为变更 | [007](./current/007-ai-analysis.md)、[008](./current/008-frontend-ui.md) | 1（**已合入**：用户反馈追问「点了没反应」——实测服务端正常，根因是追问未异步化（整页 POST 卡住等 AI，无即时反馈）+ 网关 qwen3.5-plus 当日两次 ReadTimeout（60s/180s）；`initAskComposer()` 改 fetch（Enter `requestSubmit(sendBtn)` 与点击同路，密钥面板连通测试按钮按 submitter 放行不拦），composer hint 行「思考中」点阵（不挡页面）+ 失败行内提示不丢输入；服务端复用 `_fail`/`_wants_json` 分流；174/174 用例通过；待真实环境观察一次完整异步追问；**网关超时属环境问题，异步化不解决**） |

> 已合入：[告警表补齐类型字段](./changes/2026-10-21-alarm-type-fields.md)（003 新增 3.5 节）、
> [前端 UI 改版](./changes/2026-10-21-frontend-redesign.md)（008，UI 底座先行，新功能页面直接按新样式落）、
> [订单列表内联切换监控状态](./changes/2026-10-21-order-status-toggle.md)（002 新增 3.6 节）、
> [订单列表新增「52周最低」列](./changes/2026-10-21-list-52w-low.md)（002 列表节）、
> [侧栏导航可折叠](./changes/2026-10-21-sidebar-collapse.md)（008，交互效果待人工确认）、
> [修复编辑页「实时行情」现价](./changes/2026-10-21-order-form-current-price.md)（002，现价取 warehouse）、
> [侧栏与顶栏接入实时系统状态](./changes/2026-10-21-system-status-panels.md)（004/008，含 `describe_session` 新增「午间休市」档）、
> [订单列表新增「刷新行情」按钮](./changes/2026-10-22-refresh-quotes-button.md)（008，只查库 + 只刷当前页）、
> ~~[表格行淡色底](./changes/2026-10-22-table-row-bg.md)（008，**已回退**）~~、
> [告警行/暂停行专属背景](./changes/2026-10-22-row-state-bg.md)（008，多色渐变 + 流动呼吸）、
> [静态资源加版本号](./changes/2026-10-22-static-version.md)（008，修复前端改动不生效）、
> [侧栏导航分组](./archive/changes/2026-10-23-sidebar-groups.md)（008，交易 / 监控 / 系统三组 + 指标监控徽标）、
> [账户设置落地](./archive/changes/2026-10-23-account-profile.md)（001/003/008，个人资料可写 + 默认基准指数四选 + 告警通知开关 + 每日汇总邮件）、
> [AI 追问 Composer](./archive/changes/2026-10-23-ai-composer.md)（007/008，模型选择 + 运行时密钥 + 就地连通测试）、
> [连通测试入口唯一化](./archive/changes/2026-10-23-ai-test-entry.md)（007/008，Composer 内「测试连通性」pill，参数卡按钮删除）、
> [侧栏运行状态上色](./archive/changes/2026-10-26-sidebar-status-colors.md)（008，正常绿 / 异常红，tone 由 `utils/system_status` 统一判定）。

已合入的变更见 [`spec/changes/`](./changes/)（最新：[2026-11-17 追问异步化](./changes/2026-11-17-ai-ask-async.md)）。
新建变更见 [`spec/changes/README.md`](./changes/README.md)。
**已归档**：[2026-10-21 AI 个股分析](./archive/changes/2026-10-21-ai-analysis.md)（007，2026-10-22 完成真实模型调用验证后移入
[`spec/archive/changes/`](./archive/changes/)，后续变更记录将按守则 2.7 归档）。

---

## 5. 决策记录（ADR）

| 编号 | 主题 | 状态 |
| --- | --- | --- |
| [001](./decisions/001-spec-directory-structure.md) | 采用 `rules/plans/current/changes/decisions/archive` 分组管理规格与进度 | 已接受 |
| [002](./decisions/002-frontend-stack.md) | 移除 Bootstrap / jQuery / FontAwesome CDN，自建设计系统并支持双主题 | 已接受 |
| [003](./decisions/003-indicator-rule-semantics.md) | 5 日指标用倍数式（含护栏）、指标冷却 24h、基准取沪深300 | 已接受（组合口径见 004） |
| [004](./decisions/004-indicator-combo-semantics.md) | 指标告警改为四项 AND 组 合触发（单发一条 combo 告警与一封邮件） | 已接受 |
| [005](./decisions/005-per-user-stock-code-uniqueness.md) | 股票代码按人唯一（`UNIQUE(user_id, stock_code)`）+ 监控本轮结果按代码共享 | 已接受 |
| [006](./decisions/006-turnover-source-and-caliber.md) | 成交额走东财主源 + 腾讯备源、深市取深证成指、新表亿元存储、备源 60 日保护 | 已接受 |
| [007](./decisions/007-turnover-dashboard-self-drawn-canvas.md) | 成交额看板按用户模板移植自绘 canvas（零图表依赖），Chart.js 仅保留 K 线页 | 已接受 |
| [008](./decisions/008-turnover-incremental-and-auto-sync.md) | 成交额增量窗口（约 60 交易日，与备源保护统一）+ 监控线程自动同步（默认 3h，失败也计间隔、空库跳过） | 已接受 |

---

## 6. 已知限制（Known Limitations）

2026-10-21 已完成 D-01 ~ D-12 的修复（见[变更记录](./changes/2026-10-21-m1-defect-hardening.md)）。
当前基线仍存在的限制，完整台账见 [PROGRESS.md](./PROGRESS.md)：

1. **部署必须提供配置**：未设置 `MYSQL_PASSWORD` / `SECRET_KEY` / `XUEQIU_TOKEN` / `MAIL_*` / `ALARM_RECIPIENTS` 时生产启动会直接报错（有意为之的 fail-fast）；模板见项目根目录 `.env.example`。
2. **历史凭据仍需轮换**：明文值虽已从代码删除，但曾入库，**必须在服务端全部更换**。
3. **告警冷却状态在进程内存**：多进程/多实例部署时各进程独立计数，需要多进程时应改为共享存储。
4. **交易日历为近似**：按"周一至周五 09:30–11:30 / 13:00–15:00"判定，未接法定节假日与临时休市。
5. **AI 只实测过一家网关**：`api.agicto.cn`（`responses` / `chat` 双风格均通），换厂商需各自确认返回结构；
   另**推理型模型建议把 `AI_TIMEOUT` 调到 120~180**（默认 60 在长思考时会超时，代码会正确降级为「超时失败、不落库」）。
   **2026-11-17 起 `.env` 已将 `AI_TIMEOUT` 配为 180**（代码默认值仍是 60）；若仍超时可继续上调——
   超时后「思考中」状态消失、错误行内提示，不会卡死在转圈状态。
6. **监控无页面级控制面**：无法在页面上启停监控（`get_status()` 已有数据，未接 UI）；2026-11-17 起 `/healthz` 提供探针级健康检查（数据库 + 监控线程在跑），但不等于运行时控制台（台账 T-05）。
7. **无 CI**：174 个用例只能本地运行（`./stockvenv/bin/python tests/run_all.py`，Windows 为 `stockvenv\Scripts\python.exe`）。**必须走项目自带的 `stockvenv/`**（Python 3.12 + numpy 2.5.4 + pandas 3.1.0，与 `requirements.txt` 对齐）；全局解释器的 numpy/pandas 版本不兼容会让 import pandas 的模块直接崩。
8. **负 PE 会命中 PE 档位**：亏损公司必然触发 PE 告警，当前行为已被测试锁定，是否过滤待产品决策。
9. **指标告警要求四项同时成立**（2026-10-23，[ADR-004](./decisions/004-indicator-combo-semantics.md)）：
    52 周新低 / 52 周回撤 / 20 日跑输 / 5 日倍数须 **AND** 命中才发一条 `combo` 告警；
    单条件命中不再通知，告警数量显著下降属预期，不是"没在监控"。
10. **本机回归有一个与环境相关的失败**：`.env` 里 `FLASK_DEBUG=1` 会让 `test_no_debug_by_default` 失败
    （加 `FLASK_DEBUG=0` 即通过），非代码缺陷。
11. **多用户隔离有三处残留（2026-10-26）**：
    - **每日汇总邮件仍是全局口径**：汇总所有用户近 24h 告警发到全局收件人。
      当前 `notify_daily` 默认关闭无影响，**但一旦有人开启即造成跨用户泄露**，须先逐用户改造（台账 T-10）；
    - **AI 月度调用上限全体共享**（`stock_ai_config` 是单行全局表），未按用户配额；
    - **管理员列表没有「归属用户」列**：admin 看到全量但看不出每行属于谁（台账 T-11）。
12. **角色变更需重新登录才生效**：角色在登录时写入 session，库里改角色不会让在线会话升级/降级。
    提升管理员用 `flask set-admin <username>`。
13. **必须单进程部署（2026-10-27，见 [变更记录](./changes/2026-10-27-gunicorn-deployment.md)）**：
    `gunicorn.conf.py` 固定 `workers = 1`（并发靠 gthread 线程池）。多进程会让告警冷却（T-02）、
    运行时 AI 密钥、监控线程单例全部失效；要用多进程须先解决这些进程内状态。
14. **市场成交额的边界（2026-11-12 / 11-13，009）**：本机网络东财不可达，日常同步实际走腾讯备源；
    **全量 + 库非空时只写最近 60 个交易日**（早年两源口径差异大，历史全量以 CSV 导入为准）；
    北证 2022-04-29 前无指数级成交额，合计不含北交所；当日盘中同步为累计快照，收盘后需再同步覆盖。
    **2026-11-13 起增量同步 + 监控自动同步（默认 3h）**：日常只取最近约 60 个交易日，
    窗口外的历史修正靠 `flask sync-turnover --full` 月度校准；空库不自动初始化（仍需 CSV 导入或首次手动同步）。

---

## 7. 上手路径

1. 读本文件 → 了解系统当前能力与限制。
2. 读 [`PROGRESS.md`](./PROGRESS.md) → 了解做到哪一步、下一步做什么。
3. 读 [`rules/README.md`](./rules/README.md) → 了解改动必须遵守的流程。
4. 读相关 [`current/NNN-*.md`](./current/) → 了解具体行为与验收条件。
5. 跑一遍 `python tests/run_all.py` → 确认改动没有破坏既有行为。

## 8. 本地启动（修复版）

```bash
copy .env.example .env      # Windows；Linux/macOS: cp .env.example .env
# 编辑 .env，至少填 MYSQL_PASSWORD / SECRET_KEY / XUEQIU_TOKEN / MAIL_* / ALARM_RECIPIENTS
python database.py          # 建表 + 补索引
python app.py               # 开发启动（默认 debug=0）

# 生产启动（日志打到终端）
gunicorn -c gunicorn.conf.py app:app
# 或用统一脚本：等数据库就绪 → 建表 → exec gunicorn（USE_GUNICORN=0 退回 app.py）
./start.sh
```

启动前置校验不通过会直接抛错并列出缺失项，不会带着空配置继续运行。
生产部署细节见 [`PROJECT_WIKI.md §7.3`](./PROJECT_WIKI.md)。
