# 2026-11-17-ai-ask-async：追问异步化（与「生成分析」同构）

**状态**：已合入（待真实环境观察一次完整异步追问）　|　**提出日期**：2026-11-17　|　**负责人**：用户 + Agent
**受影响规格**：[007 AI 个股分析](../current/007-ai-analysis.md)、[008 前端 UI](../current/008-frontend-ui.md)

---

## 1. 问题与动机

用户反馈追问「点了没反应，是不能用吗？」。排查结论（日志 + test client 实测）：

- **服务端完全正常**：`POST /stock/ai/ask` 路由、校验、落库、回跳链路实测 302 成功，问答记录正常展示；
- **真相一（前端）**：追问此前**没有**像「生成分析」那样异步化（同日早些时候只改了 analyze）——
  点发送是原生整页 POST，浏览器标签页卡住等 AI 响应，**期间没有任何即时反馈**，观感就是「没反应」；
- **真相二（网关）**：`logs/stock_app.log` 显示当日两次真实调用 ReadTimeout
  （13:09 `timeout=60s`、14:09 `timeout=180s`，`api.agicto.cn` 的 qwen3.5-plus），
  等满超时也只是失败回跳——进一步放大了「没反应」的观感。

本变更只解决真相一（前端形态）；真相二是网关侧问题（模型响应极慢或不可用），
处置见 §6「未验证范围」与 README 已知限制的既有条目。

## 2. 变更类型

- [x] **行为变更 + 缺陷修复**：追问提交从原生整页 POST 改为 fetch 异步提交（渐进增强）
- [ ] 新增能力 / 技术重构：不涉及

## 3. 旧约定 → 新约定

| 项 | 旧约定 | 新约定 |
| --- | --- | --- |
| 追问提交方式 | 原生整页 POST，标签页卡住等 AI 响应（最长 180s），无即时反馈 | fetch 异步提交（`X-Requested-With: fetch`），composer hint 行显示「思考中」点阵动画，**不挡页面**，等待期间可切换其它页面 |
| 追问失败反馈 | flash 红条 + 整页回跳（刚写的问题随回跳丢失） | 行内提示（`#ai-ask-error`），**输入框内容不丢**，可改后重发 |
| 追问成功反馈 | flash 成功条 + 302 回跳 | JSON `{ok, redirect}` → `window.location` 整页落定到该条问答（`report_id` 定位），flash 照常入会话 |
| Enter 发送 | 原生隐式提交（整页） | `box.requestSubmit(sendBtn)` 与点击同路走异步；老浏览器无 `requestSubmit` 时退回 `box.submit()` 原生整页（渐进增强） |
| 密钥面板按钮 | 原生整页提交到 `/stock/ai/test` | **不变**：submit 监听按 `event.submitter !== sendBtn` 放行，连通测试/换回环境变量两个按钮不被拦截 |
| 无 JS 时 | 原生整页 POST | **不变**：form 保留原生 `method`/`action`，`_wants_json()` 按头分流，无头仍走 flash + 回跳 |

## 4. 影响面

- 涉及模块/文件：
  - `views/ai_analysis.py`（`ask()`：所有失败分支走既有 `_fail()` 分流，上游失败 502；
    成功分支 `_wants_json()` 时返回 `{ok, redirect}`）
  - `templates/ai_analysis.html`（composer 内 `#ai-ask-thinking` 思考态 + `#ai-ask-error` 行内错误槽）
  - `static/js/theme.js`（`initAskComposer()`：异步提交 + 思考态/错误切换 + `requestSubmit(sendBtn)`）
  - `static/css/theme.css`（`.ask-thinking` 及 `[hidden]` 兜底，复用 `.ai-thinking-dots` 点阵）
  - `tests/test_ai_ask_async.py`（**新模块** 11 例）
- 涉及数据表 / 是否需要迁移：**无**（`ask()` 落库逻辑一行未动）。
- 是否影响既有数据：不影响。
- 是否需要新增/修改配置：无（`AI_TIMEOUT` 维持 180）。

## 5. 实施要点

1. **与 analyze 完全同构**：`_fail()` / `_wants_json()` 是上轮 analyze 异步化时抽的共用件，
   本轮 ask 直接复用，没有新增分流机制；失败 JSON **不落 flash**（错误行内展示，不污染后续页面）。
2. **密钥面板是 submit 按钮聚集区**：composer 一个 form 里挂着「发送追问」+「用这个密钥测一下」+
   「用回环境变量」三个 submit。异步化必须按 `event.submitter` 精确只拦发送键——
   测试用 `event.submitter !== sendBtn` 断言锁死，防止以后误拦连通测试。
3. **Enter 与点击必须同路**：单独 `requestSubmit()`（无参）时 `event.submitter` 为 null，
   会被上面的精确拦截漏掉导致 Enter 退化成整页提交——故传 `sendBtn` 参数；
   `initSubmitOnce`（防重复提交）对发送键 `data-keep-content` 只禁用不换文案，不受影响。
4. **disabled 状态可逆**：服务端按「已就绪 + 有上一轮分析」静态渲染 disabled；
   JS 记录初始禁用态（`sendWasDisabled`），异步期间统一禁用、失败后恢复原状，
   不会把「本来就不该能提交」的状态修好。

## 6. 验证范围与结果

| 验证项 | 方法 | 结果 |
| --- | --- | --- |
| 模板钩子 | 断言 `#ai-ask-thinking` / `#ai-ask-error` / `data-ai-ask-error-text` / 原生 formaction | 通过 |
| JS 接线 | 断言 fetch 头 / csrfHeader / `event.submitter !== sendBtn` / `requestSubmit(sendBtn)` | 通过 |
| CSS 兜底 | 断言 `.ask-thinking[hidden] { display: none; }`（inline-flex 会盖掉 UA [hidden]） | 通过 |
| JSON 校验失败 | 空 question → 400 `追问内容不能为空`，不落 flash | 通过 |
| JSON 无上一轮分析 | `latest_analysis` 空 → 400 `请先生成一次分析，再进行追问` | 通过 |
| JSON 上游失败 | call_ai 失败 → 502 `追问失败：…`，不落 flash | 通过 |
| JSON 成功 | 200 `{ok, redirect: …report_id=7}` + 成功 flash 入会话 | 通过 |
| 无头渐进增强 | 不带 fetch 头：空问题/失败 302 + flash、成功 302 带 report_id | 通过（11 例） |
| 全量回归 | `unittest discover -s tests -t .` | **174 例全部通过**（163 + 11） |

- 实际验证到的范围：上述全部（静态契约 + test client 行为，不真调网关）。
- **未验证**的范围：① 真实浏览器里 Enter / 点击 / 密钥面板按钮三路径的实际行为
  （`requestSubmit(sendBtn)` 的 submitter 语义、面板按钮不被拦截——建议人工过一遍）；
  ② **网关本身**：`api.agicto.cn` 的 qwen3.5-plus 当日两次 ReadTimeout（60s / 180s）。
  异步化只解决「等的时候页面卡死」，不解决网关慢/不可用——若继续超时，
  建议在 composer 的模型下拉里换 `gpt-4o-mini` / `kimi-k2.5` 等模型实测，
  或检查网关密钥额度与线路；这属于环境问题，不在本变更范围。

## 7. 合入清单

- [x] 代码已合并
- [x] `../current/007-ai-analysis.md` 已更新（§6 行为约定 / §7 验收 / 相关变更链接）
- [x] `../current/008-frontend-ui.md` 已更新（AI 页硬约束「只异步化生成分析」→「生成分析与追问」）
- [x] `../PROGRESS.md` 模块进度与测试计数已更新（163 → 174）
- [x] `../README.md` 进行中变更表已同步
- [x] `../PROJECT_WIKI.md` 路由表与使用步骤已同步
- [ ] 涉及重要取舍时已补 [`../decisions/`](../decisions/) 决策记录——**不需要**：与 analyze 同构的既有模式复用，无新架构决策
- [x] 本目录已移入 `../archive/changes/`（待真实环境观察一次完整异步追问后）
