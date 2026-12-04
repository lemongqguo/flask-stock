# 2026-11-17-ai-analyze-async：「生成分析」异步化（分析中浮层） + AI_TIMEOUT 调到 180

**状态**：已合入（待真实环境观察：真实网关下一次完整异步分析）　|　**提出日期**：2026-11-17　|　**负责人**：用户 + Agent
**受影响规格**：[007 AI 个股分析](../current/007-ai-analysis.md)、[008 前端UI](../current/008-frontend-ui.md)

---

## 1. 问题与动机

线上日志（`stock_app.log`）里 AI 调用持续 60s 读超时：

```
requests.exceptions.ReadTimeout: HTTPSConnectionPool(host='api.agicto.cn', port=443): Read timed out. (read timeout=60)
```

两个问题：

1. **超时根因**：`.env` 的 `AI_TIMEOUT=60`，而 `qwen3.5-plus` 是推理型模型，单次输出 3k+ tokens 时
   60s 经常不够（007 规格 §8 已知限制早已建议 120~180，但 `.env` 没跟着调）。
2. **「生成分析」点击后整页 POST 干等**：浏览器只有标签页转圈，用户不知道是在等模型还是页面卡死；
   推理型模型一跑就是 1~3 分钟，干等期间既不能取消也不敢刷新（刷新丢表单）。
   且失败走 flash + 回跳，用户刚在表单里改的模型 / 维度参数**被回跳清空**，要重填一遍。
3. **首版全屏浮层挡住页面**（用户反馈）：第一版做了 `position:fixed` 全屏「正在分析中」浮层，
   但分析期间侧栏导航也点不了，没法切换其它页面——反馈方式本身成了新问题。

## 2. 变更类型

- [x] **缺陷修复**：`.env` 配置与规格建议脱节（AI_TIMEOUT 60s 对推理型模型过短）
- [x] **行为变更**：「生成分析」从整页 POST 干等改为异步提交 + 「分析中」浮层 + 失败行内提示
- [x] **新增能力**：`analyze` 路由按请求头分流 JSON / flash+redirect 两种响应

## 3. 旧约定 → 新约定

| 项 | 旧约定 | 新约定 |
| --- | --- | --- |
| AI_TIMEOUT | `.env` 配 `60`（默认值），推理型模型频繁超时 | `.env` 配 `180`（两行注释说明理由）；**代码默认值仍是 60**，`.env.example` 注释同步提示推理型模型建议 120~180 |
| 生成分析提交 | 整页 POST，浏览器标签页转圈干等；失败 flash + 回跳丢参数 | JS 拦截 submit 走 `fetch`（`X-Requested-With: fetch`），空态卡片里显示**「思考中...」**（腾讯客户端式点阵呼吸动画 + "可以先去别的页面看看"提示，**不挡页面**）；成功 `window.location` 落报告页（flash 照常展示），失败**行内提示**、思考态消失、表单参数不丢 |
| analyze 响应 | 一律 flash + redirect | 带头（fetch）→ JSON：失败 `{ok:false,error}`（参数类 400 / 上游类 502，**不落 flash**），成功 `{ok:true,redirect,verdict,tokens,parsed}`；不带头（无 JS / 渐进增强）→ 原有 flash + redirect 一行不变 |
| 防重复 | 按钮 `data-submit-once` 变「提交中…」 | 保留；思考期间按钮禁用，「思考中...」本身即"正在分析中"的显式反馈 |

## 4. 影响面

- 涉及模块/文件：
  - `.env`（`AI_TIMEOUT` 60 → 180 + 注释）、`.env.example`（注释更新，值保持 60）
  - `views/ai_analysis.py`（新增 `_wants_json()` / `_fail()`；`analyze()` 失败分支改走 `_fail`，成功分支按头分流）
  - `templates/ai_analysis.html`（按钮加 `data-ai-analyze`；`#ai-analyze-error` 行内错误槽；空态卡片内 `#ai-empty-idle` 空闲文案 + `#ai-thinking` 思考态）
  - `static/js/theme.js`（新增 `initAiAnalyze()`：拦截 form submit 的 `event.submitter === btn` 判定，覆盖点击与 Enter 两条路径）
  - `static/css/theme.css`（`.ai-thinking` 点阵呼吸动画 + title / hint、`.ai-analyze-error` 行内错误，含 `[hidden]` 双保险）
  - `tests/test_ai_analyze_async.py`（**新模块** 12 例）
- 涉及数据表 / 是否需要迁移：**无表结构变更，无迁移**。
- 是否影响既有数据：不影响。JSON 失败不落 flash、不写报告；成功路径与旧版落库字段完全一致。
- 是否需要新增/修改配置：**无新配置**；`.env` 的 `AI_TIMEOUT` 值 60 → 180（配置值变更，非新变量）。

## 5. 实施要点

1. **渐进增强两条路都要通**：按钮仍是 `type="submit" form="ai-params" formaction="/stock/ai/analyze"`，
   无 JS 时原生整页 POST 行为不变；有 JS 才拦截。`event.submitter === btn` 判定保证只异步化
   「生成分析」，同表单里「保存参数」等其他 submit 不受影响（Enter 提交也覆盖）。
2. **CSRF 不断**：fetch 带 `csrfHeader()`（2026-11-17 安全批次的 `X-CSRFToken`），与普通 POST 同一套校验。
3. **flash 语义**：JSON 成功路径**照常** `flash`（`window.location` 落到报告页时原样展示）；
   JSON 失败路径**不落 flash**（错误在思考态下方的行内槽展示，不污染后续页面）。
4. **`_fail` 分流**：fetch → `jsonify({ok:false,error})` + 状态码（参数类 400，上游失败 502）；
   普通 POST → 原有 `flash + redirect`。追问 `ask` 路由**不在本次范围**（仍走整页 POST）。
5. **「思考中」放在空态卡片里，不做全屏浮层**（用户反馈）：`position:fixed` 遮罩会挡住侧栏导航，
   分析期间无法切换其它页面。现在空闲文案（`#ai-empty-idle`）与思考态（`#ai-thinking`，点阵呼吸
   动画 + "思考中..." + "可以先去别的页面看看，完成后回到这里报告会自动展示"）互斥切换，
   都在 `.ai-empty` 卡片内；`.ai-thinking` 用 `display:flex`，会盖掉 UA 默认的 `[hidden]` 样式，
   CSS 里显式写 `.ai-thinking[hidden] { display: none; }`。有旧报告可看时（没有空态卡片）
   两个钩子引用都是 null，JS 静默跳过，反馈退化为按钮禁用态 + 完成后回跳报告页。

## 6. 验证范围与结果

| 验证项 | 方法 | 结果 |
| --- | --- | --- |
| 模板静态契约 | 断言：按钮保留原生 formaction + `data-ai-analyze`；「思考中」/ 空闲 / 错误槽 data 钩子在位；**模板不含全屏浮层**（锁死不挡页面） | 通过（4 例） |
| JS / CSS 静态契约 | 断言：`initAiAnalyze()` 定义与注册、`X-Requested-With: fetch` 头、`csrfHeader()`、`event.submitter` 判定、`[hidden]` 兜底 | 通过（同上 4 例内） |
| JSON 失败路径 | test client：缺 stock_id 400 / 未就绪 400 / 标的不存在 400 / 上游失败 502，均不落 flash | 通过（4 例） |
| JSON 成功路径 | test client：200 + `redirect`（含 `report_id=7`）/ verdict / tokens / parsed，成功 flash 照常 | 通过（1 例） |
| 渐进增强 | test client 无 fetch 头：失败 302 + flash error、成功 302 跳报告页 | 通过（3 例） |
| 全量回归 | `tests/run_all.py`（= `unittest discover -s tests -t .`） | **158 例全部通过**（146 + 12） |

- 实际验证到的范围：上述全部（test client 行为契约 + 静态契约）。
- **未验证**的范围：真实浏览器里的「思考中」点阵动画观感与切换页面后回来的实际表现（未启动本地服务人工点击）；真实网关下一次完整异步分析
  （`AI_TIMEOUT=180` 是否还需再调，待真实环境观察）。

## 7. 合入清单

- [x] 代码已合并
- [x] `../current/007-ai-analysis.md` 已更新为新的有效约定（§2.1 路由表 / §6 行为约定 / §7 验收 21 / §8 已知限制）
- [x] `../current/008-frontend-ui.md` 已更新（AI 页硬约束补「生成分析」异步化与浮层约定）
- [x] `../PROGRESS.md` 模块进度与缺陷台账已更新（本轮进度 + 变更历史 + 测试计数 158）
- [x] `../README.md` 已知限制已同步（AI_TIMEOUT 项、测试计数、进行中变更表）
- [ ] 涉及重要取舍时已补 [`../decisions/`](../decisions/) 决策记录——**不需要**：渐进增强与请求头分流是既有模式（2026-10-22 刷新行情 fetch 同款），无新架构决策
- [x] 本目录已移入 `../archive/changes/`（待真实环境观察一次完整异步分析后）
