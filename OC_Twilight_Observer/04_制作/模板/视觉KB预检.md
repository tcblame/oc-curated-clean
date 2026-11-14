# 视觉生成记忆核验、执行设计与像素验收表

> **历史兼容模板（legacy）**：新任务不要直接复制本表，也不要手工填写
> `READY/YES`。请先编写 TaskSpec，再运行 `04_制作/工具/视觉工作流.py --prepare`；
> 本表仅用于已经存在的旧任务追溯与迁移。

> 每个实际生成版本复制到 `02_故事/<故事>/审核/生成预检_vNNN.md`。模型调用前填写 A–F；生成后用 `view_image` 查看原图并填写 G–H。Prompt 不是像素证据。

## 0. 上下文恢复与执行状态

```text
EXECUTION_STATE: DESIGN
MODEL_CALL_ALLOWED: NO
MODEL_CALL_IN_FLIGHT: NO
AUTHORIZATION_STATUS: absent
MODEL_REVIEW_VERDICT: not_run
USER_VERDICT: not_provided
USER_VERDICT_EVIDENCE:
CURRENT_DELIVERY_STATE: pending
RETRIEVAL_ID:
RETRIEVAL_SCOPE:
TASK_SCOPE_CHANGED: YES | NO
KB_WRITE_PENDING: YES | NO
PROMPT_ONLY_ALLOWED: YES | NO
PREFLIGHT_PATH:
PREFLIGHT_OUTPUT_PATH:
MAX_GENERATION_ATTEMPTS: 3
GENERATION_ATTEMPTS_COMPLETED: 0
LAST_COMPLETED_STAGE:
EXECUTION_STATE_FILE:
BASE_EXECUTION_STATE: DESIGN
STATE_REVISION: 1
STATE_CONSISTENCY: canonical
ROUTE: MODEL_FULL_PAGE | PANEL_COMPOSITE
USER_METHOD_DECISION: not_provided | MODEL_FULL_PAGE | PANEL_COMPOSITE
USER_RESULT_VERDICT: not_provided | accepted | rejected
P1_SOURCE:
P2_SOURCE:
P3_SOURCE:
P4_SOURCE:
```

状态默认从 `DESIGN/NO` 开始。`审核/执行状态_vNNN.json` 是唯一机器状态源；本 Markdown 只能由状态工具投影，不能手工改成 `READY/YES`。先完成 A–E 和 F 表除最后两行状态确认外的门禁；全部为“是”、当前证据已核验且没有阻塞项时，使用 `视觉执行状态.py --authorize` 写入明确授权，状态机才会派生 `READY/YES`。上下文压缩、恢复会话或发现证据冲突时，状态机必须进入 `RECONCILIATION_REQUIRED/NO` 或回到 `DESIGN/NO`，不能只改文字。每次模型调用返回后立刻把 `MODEL_CALL_ALLOWED` 重置为 `NO`，状态再依次使用 `GENERATED`、`REVIEWED`、`CLOSED`，不得跳过中间状态。

### 文件身份与 SHA 复用

同一逻辑任务内，绝对路径、文件大小和修改时间未变化时直接沿用已有登记，不因恢复、压缩、普通引用或审核重试而重新计算/验证 SHA-256。只有首次登记且要跨 Agent/任务/会话交接、确认面板来源、最终归档/交付、文件元数据变化或身份冲突时才计算或复核；已登记值可直接引用，用户回复默认不展示。完整图、审核裁切和局部裁切不得在父 Agent与子 Agent之间重复传递原始图片或 Base64。

## A0. 目标锁

*   **TARGET_LOCK_STATUS**：`proposed` / `confirmed` / `rework_required`
*   **TARGET_LOCK_SCOPE**：`process-update-only` / `model-call-eligible`
*   **USER_GOAL**：一句普通话目标句；不得直接复制旧 Prompt。
*   **APPROVED_DIRECTION**：用户当前确认的产品、动作、构图或路线。
*   **NON_GOALS**：本轮明确不做的结构、镜头、拆解或额外组件。
*   **REFERENCE_DIRECTION**：参考图只承担的身份、外观、动作或关系职责。
*   **SUCCESS_TEST**：生成后只按模型原图可见像素回答的二元项。
*   **USER_APPROVAL_EVIDENCE**：用户原话或当前批准文件路径；“继续”不能单独作为复杂路线确认。
*   **ROUTE_REVISION_REASON**：相对上一版为什么改变目标或执行载体。

### A1. 路线与方法／结果双状态

* **路线触发词（默认切换到 `PANEL_COMPOSITE`）**：保留原图、保留某格、替换进第一版／上一版、把第二版的图二换进去、直接塞回去、拼图、拼接、组合原图、不要重绘、不要重新生一整页。
* **整页模型触发词（保持 `MODEL_FULL_PAGE`）**：保留动作、保留内容、参考这个姿势重新画、按这个构图重新生成、重绘整页。
* 只要同一句同时出现“结果不错／全正确／保留”和“用拼接／替换”，必须分别记录 `USER_METHOD_DECISION` 与 `USER_RESULT_VERDICT`；后者不能覆盖前者。
* `PANEL_COMPOSITE` 必须填写 `P1_SOURCE`～`P4_SOURCE`（版本、绝对路径、尺寸、格式、坐标、用途）；首次跨上下文交接、来源确认、归档交付或来源变化时补充 SHA-256，未变化时沿用已有登记。任一来源未冻结时，`MODEL_CALL_ALLOWED: NO` 且不得输出完整合成页。
* `MODEL_FULL_PAGE` 不得把“保留 P2/P3”写成原像素已保留；若用户要原像素替换，必须改走 `PANEL_COMPOSITE`。

目标未确认、用户已退回旧方案、或 `USER_APPROVAL_EVIDENCE` 为空时，必须保持 `DESIGN/NO`。仅修改流程和记忆时可以确认目标锁，但 `TARGET_LOCK_SCOPE` 必须为 `process-update-only`，不得因此调用模型。

## A. 版本与审批门禁

*   **故事 ID / 标题**：
*   **生成版本**：vNNN
*   **故事审批状态**：
*   **本轮允许优化**：
*   **本轮禁止改变**：
*   **阻塞项**：无 / 有（有则禁止调用模型）

## B. Personal KB 记忆检索记录

*   **逻辑任务查询**：
*   **retrieval ID**：
*   **真实检索回执**：项目相对路径、已登记身份（首次绑定或回执变化时记录 SHA-256）、`created_at`
*   **回执新鲜度上限**：默认 168 小时；超过上限不得生成
*   **是否复用同任务结果**：是 / 否
*   **RETRIEVAL_SCOPE**：该 retrieval 实际查询覆盖的资产、版本、状态、组件和失败类型
*   **KB_COVERAGE_ANCHORS**：当前任务必须覆盖的 3–10 个具体锚点
*   **COVERAGE_GAPS**：未被 query / hits 覆盖的当前锚点；无则写“无”
*   **TASK_SCOPE_CHANGED**：是 / 否；例如从单一动作扩展到多 panel、内部、爆炸、制造拓扑
*   **命中记录 ID 与标题**：
*   **实际采用分类**：`used-locate` / `used-decide` / `used-fix` / `used-write` / 无适用命中
*   **未采用命中及原因**：
*   **KB_EVIDENCE_STATE**：逐条填写 `fresh` / `fresh_worktree` / `diverged` / `needs_recheck` / `dirty_worktree` / `unresolvable` / `conflicted`
*   **允许用途**：当前决定 / 当前修复 / 仅历史排雷 / 仅定位当前真源
*   **RECORD_ACTION**：`no-change` / `refresh` / `update` / `supersede` / `pending`
*   **当前证据核验文件**：
*   **KB 本轮作用**：历史排雷 / 定位真源 / 改变执行方向 / 无实质增强
*   **PromptPackage**：路径与已登记身份（首次绑定或文件变化时记录 SHA-256）
*   **MemoryApplication**：路径与已登记身份（首次绑定或文件变化时记录 SHA-256）

没有真实 retrieval ID 或可复用同任务结果时，本表不得标记为可生成。复用旧 retrieval 前必须比较 `RETRIEVAL_SCOPE` 与 `KB_COVERAGE_ANCHORS`；存在 `COVERAGE_GAPS` 或 `TASK_SCOPE_CHANGED=是` 时，不得仅因资产 ID 相同就标记“已使用 KB”，应补充一次覆盖新增锚点的检索或明确记录当前无历史经验。检索后没有适用命中可以继续，但必须填写“无适用命中”，不得强行采用无关经验。

客户端不接受只填 retrieval ID 的自述。任务必须绑定符合 `personal-kb.retrieval-receipt/v1` 的真实回执、`PromptPackage` 和 `MemoryApplication`；首次绑定或相关文件状态变化时校验文件身份/哈希，状态未变时沿用已有登记，不重复计算。还要校验回执时间、当前 scope anchors 覆盖及命中 freshness。任何 `used-*` 只能引用回执中 `freshness_state=fresh` 或已明确核验的 `fresh_worktree` hit；`diverged` 和 `needs_recheck` 只能用于历史排雷，不能直接改变当前目标。`used-fix` 还必须记录当前证据、实际执行载体、修改前后 artifact/hash 和生成后二元验收项。证据“过时”表示绑定快照不再证明当前文件，不表示错误经验应该删除。

## B1. 官方网络研究（可选）

需要了解模型或官方 API 的当前能力时，可以让项目工具读取白名单官方文档并生成带 URL、时间、状态码、内容哈希和快照的网络研究回执。它证明“官方页面在某时刻被读取”，不证明当前代理模型一定支持该能力，也不会自动修改 Prompt、参考图或 `READY` 状态。

任务需要引用研究回执时，必须在任务 JSON 填写 `network_research.required`、回执路径、SHA-256、`max_age_hours` 和 `prompt_impact`。`prompt_impact=none` 才能直接作为当前任务的背景证据；`pending_manual_compilation` 必须先新建 Prompt 版本并回到 `DESIGN`，不能把网页内容直接拼进 Prompt 或自动生图。研究 URL 只允许官方域名，重定向也必须继续通过白名单。

## B2. 新纠错与失败家族

*   **本轮新增用户纠错是否先写入项目证据**：是 / 否 / 无新增；路径：
*   **用户是否推翻旧通过结论**：是 / 否；被覆盖版本与新状态：
*   **KB_WRITE_PENDING**：是 / 否；待 add / update 的长期结论：
*   **RECORD_ACTION**：本轮对每条相关记录执行 `refresh` / `update` / `supersede` / `no-change`；未完成则保留 `pending`，不能声称闭环完成。
*   **PRIMARY_FAILURE_OWNER**：`REQ` / `SPEC` / `REF` / `MODEL` / `REVIEW` / `API` / 首次生成不适用
*   **SECONDARY_FAILURE_OWNER**：无或最多两项
*   **归因可见证据**：原图、Prompt、参考覆盖、用户裁决、API 日志或错误验收项
*   **REFERENCE_COVERAGE_GAP**：是 / 否；缺少哪一种关系载体
*   **ROUTE_DECISION**：下一步具体修改哪一层
*   **EXECUTION_CARRIER_CHANGED**：是 / 否；改变了什么

| 失败家族 | 当前可见症状 | 已连续出现版本 | 同路线连续失败次数 | 根因假设与证据 | 下一执行载体 |
| --- | --- | --- | --- | --- | --- |
|  |  |  |  |  | Prompt / 几何引导板 / 动作板 / 组件拓扑板 / 改机位 / 改模型 |

同一失败家族连续两次后必须写 `PROMPT_ONLY_ALLOWED: NO`，停止给旧 Prompt 追加同义补丁。更换执行载体并建立新证据后，才可重新评估。

错误很多时，先按责任层和失败家族归一化，不把每个症状直接变成一条 KB：

1. `REQ/SPEC/REF/TOPOLOGY/MODEL/API/DELIVERY/REVIEW/STATE/ACCEPTANCE` 先确定下一步应修改哪一层。
2. 同一根因的不同表面症状合并到同一个 `failure_family`；单次 HTTP、Base64、下载或目录问题只留在运行日志。
3. 同一失败家族在两个独立任务中复发，或同一路线连续两次复发并有原图／接口证据时，更新既有记录或提出 `KB_WRITE_PENDING`；已有同义记录优先 update/supersede，不重复 add。
4. 只有经过当前文件、原图和用户裁决核验的根因、适用条件、换路动作和二元验收项才进入长期 KB。

## B3. 四指标状态

“检索过”只证明 Recall 流程可能执行过，不能代表 KB 有效。每轮分别记录：

| 指标 | 本轮状态 | 证据 | 结论 |
| --- | --- | --- | --- |
| Recall | `pass` / `fail` / `unknown` | 固定 Recall@5 报告、真实 retrieval 回执 | 是否找到相关历史记录 |
| Adoption | `pass` / `fail` / `unknown` | `decide/fix/write` 的 MemoryApplication、执行载体、closeout 成功 ID | 是否真的改变了当前决定 |
| Outcome | `improved` / `unchanged` / `worsened` / `unknown` | 同一失败家族的硬错误前后数量和原图复核 | 采用后同类硬错误是否减少 |
| User acceptance | `accepted` / `rejected` / `mixed` / `not_provided` | 用户明确文字或项目批准记录 | 用户是否明确接受 |

Adoption 的 `locate` 只能记为“定位当前真源”，不进入改变决定的分子。Outcome 缺少前后硬错误基线时必须写 `unknown`。AI 像素通过或目录进入 `AI同意/` 不等于 User acceptance。

归因按 `视觉生图失败归因与换路.md` 的固定顺序执行。没有本地原图只能归 `API`；目标未批准归 `REQ`；Prompt 本身错误归 `SPEC`；关键关系不在参考中归 `REF`；只有前三层均通过且同一错误连续复发，才归 `MODEL`；漏判可见错误或验收表本身错误归 `REVIEW`。下一动作未针对主要责任层时禁止调用模型。

## C. 参考图角色分工

| 图像 | 文件 | 角色 | 是否用户批准 | 禁止继承内容 |
| --- | --- | --- | --- | --- |
| Image 1 |  | identity reference |  |  |

用户整体否定的旧图不得作为身份或构图参考；若作为局部 `edit target`，必须写明仅允许改动的区域与所有不变量。

## D. 故事与状态机

*   **一句话因果链**：
*   **Panel 1 初始状态**：
*   **Panel 2 唯一变化**：
*   **Panel 3 唯一变化**：
*   **Panel 4 唯一变化**：
*   **固定物件清单**：数量、结构、连接点、支撑面、携带侧、解剖学左右手归属。
*   **持续痕迹清单**：形状、颜色、首次出现格、后续位置。
*   **空间圣经与摄影轴**：屏幕左 / 中 / 右固定锚点，近景保留的两个背景锚点。

## E. 历史记忆到执行层的映射

| 历史风险或成功经验 | 历史像素证据 | 当前证据核验 | 本轮是否适用 | 执行载体 | 生成后二元问题 |
| --- | --- | --- | --- | --- | --- |
|  |  |  | 是 / 否 | Prompt / 身份参考 / 物件主图 / 动作板 / 场景板 / 构图 / 参数 / 仅验收 |  |

本轮适用的历史风险没有执行载体或二元问题时，禁止调用模型。不适用的风险不得为了形式继续写入 Prompt。

## F. 调用前硬门禁

| 门禁 | 是 / 否 | 证据 |
| --- | --- | --- |
| 故事已审批，且本轮没有实质改写 |  |  |
| 已使用或复用 Personal KB，并核验当前证据 |  |  |
| retrieval 覆盖当前全部关键锚点；无未处理的 `COVERAGE_GAPS` |  |  |
| 新用户纠错和被推翻的通过结论已先写入项目证据 |  |  |
| `KB_WRITE_PENDING=NO`，或已明确本轮为何不应写长期 KB |  |  |
| 同一失败家族若已连续两次，`PROMPT_ONLY_ALLOWED=NO` 且已更换执行载体 |  |  |
| 上一版本失败时已填写主要责任层，且本轮 `ROUTE_DECISION` 直接修复该层 |  |  |
| 主要责任若为 `REF` 或 `MODEL`，本轮不是只改 Prompt |  |  |
| 所有本轮适用风险已有执行载体并进入 G 表 |  |  |
| 未把不适用或无关的历史经验强行堆入 Prompt |  |  |
| 参考图均有明确角色且没有误用用户退回图 |  |  |
| 固定物件、左右手、状态变化和摄影轴可客观检查 |  |  |
| 画内文字逐字确认，且已分配足够画面面积 |  |  |
| 输出路径、版本号和日志目标已确定 |  |  |
| `PREFLIGHT_OUTPUT_PATH` 与任务 JSON 完全一致 |  |  |
| 真实检索回执未过期，并覆盖当前全部 scope anchors |  |  |
| PromptPackage / MemoryApplication 已通过 JSON Schema 和磁盘哈希校验 |  |  |
| `GENERATION_ATTEMPTS_COMPLETED < MAX_GENERATION_ATTEMPTS <= 3` |  |  |
| `TARGET_LOCK_STATUS=confirmed`，且 `USER_GOAL`、`NON_GOALS`、`SUCCESS_TEST` 已通过当前证据核验 |  |  |
| `KB_EVIDENCE_STATE` 已逐条填写，过期命中没有被当作当前决定依据 |  |  |
| 已读取 `Codex视觉生产执行提示词.md`，且状态字段与本文件路径一致 |  |  |
| 唯一执行状态 JSON 已存在、绑定哈希一致且投影无冲突 |  |  |
| 状态机已写入 `READY`，并由 `READY + confirmed 授权 + 无冲突` 派生 `MODEL_CALL_ALLOWED=YES` |  |  |

F 表中的阻断门禁为“否”时禁止调用模型；非阻断提示项可以记录为 warning，但不能把 warning 当成阻断项。

调用前最后一行必须明确写成：`MODEL_CALL_ALLOWED: YES`。该行必须是状态机投影结果，不是人工授权。除此之外，任何“应该可以”“基本完成”“暂时跳过”都视为 `NO`。

## G. 生成后可见像素验收

> 必须先看完整原图，再看单格和必要的诊断裁切。每项仍填写“是 / 否 / 不适用”，并记录原图中能直接看到的证据。普通任务默认判断整体是否可用，不要求逐像素一致。

先进行不看 Prompt 和旧评分的整页盲审，记录故事是否清楚、表演是否正确、构图是否自然；再进行下表的可见像素验收，防止被生成意图暗示。每一行必须标注本任务的 `hard` 或 `soft`。未明确标注的普通任务检查默认按 `soft` 处理；`strict` 才把所有适用检查提升为 `hard`。

| 检查项 | 默认级别 | 是 / 否 / 不适用 | 原图可见证据 |
| --- | --- | --- | --- |
| 页面格数、顺序和分隔正确 | hard |  |  |
| 所有必需文字在完整页面尺度清晰、内容正确、归属正确 | hard（用户明确要求逐字时） |  |  |
| 人物或核心物件身份没有明显错误 | hard |  |  |
| 关键动作、因果关系和页面布局可以直接理解 | hard |  |  |
| 解剖学左右手的物件归属符合本轮故事要求 | hard（适用时） |  |  |
| 固定物件的核心数量、用途和关键连接关系正确 | hard（适用时） |  |  |
| 无重复人物、禁用元素或明显影响任务目标的结构错误 | hard |  |  |
| 人物比例、鞋和主体是否完整可见 | soft（除非本轮明确要求） |  |  |
| 摄影轴、背景锚点和视角大体符合方案 | soft（镜像或导致故事误读时升级 hard） |  |  |
| 卷尾弧度、发束内部线条数量、碎发位置和星饰细小角度大体自然 | soft |  |  |
| 正面、侧面、背面及非修改区域存在轻微差异 | soft |  |  |
| 其他适用的历史风险：仅当影响本轮目标时升级为 hard | soft / 按任务标注 |  |  |

G 表仍须逐项填写，但 `overall-usable` 下只有适用 `hard` 项为“否”才进入 `pixel-review-failed`、`MODEL_REVIEW_VERDICT=blocked` 和 `拒绝/`；只有 `soft` 项为“否”时，记录质量问题，整体仍可为 `passed` 并进入 `AI同意/`。`strict` 下所有适用项按 `hard` 处理。AI 通过仍需用户明确确认，用户退回时再迁移到 `拒绝/`。

## H. 复核与 KB 收尾

*   **完整原图已用 `view_image` 查看**：是 / 否
*   **诊断裁切**：无 / 有；路径与用途：
*   **生成后验收最终结论**：hard 全部通过 / 有 hard 失败；soft 问题：无 / 有
*   **正式 review 文件**：
*   **图片流转位置**：AI同意 / 拒绝（只有用户明确否定或要求重生成时选择“拒绝”）
*   **新增用户反馈是否写入角色反馈库**：是 / 否 / 不适用
*   **KB 召回效果**：命中并适用 / 命中但不适用 / 已知经验未召回 / 无历史经验
*   **执行层效果**：采用后未复发 / 采用后仍复发 / 不适用
*   **是否需要新增或更新长期记忆**：否 / 是；出错点、根因、不适合方法、有效方向、适用条件与证据：
*   **本轮用户纠错已写入项目证据**：是 / 否 / 不适用；路径：
*   **KB_WRITE_PENDING 已处理**：是 / 否 / 不适用；新增或更新 entry ID：
*   **成功经验资格**：只有 `MODEL_REVIEW_VERDICT=passed`、`USER_VERDICT=accepted`、原图证据和适用条件同时存在时，才可写入 `experience`；否则只能写 `pitfall`、`requirement` 或 `issue`。
*   **KB outcome event**：每条已采用 hit 的 event ID / 结果不可观察；`recurrence`：；`user_verdict`：
*   **KB closeout**：成功 / 失败；`retry_safe`：
*   **日志已同步**：Iteration / Production Log / Visual Database Log

完成复核后使用状态工具迁移到 `REVIEWED/NO`；可观察结果事件、迭代记录、生成日志、视觉数据库日志和 KB closeout 均完成后，才使用状态工具迁移到 `CLOSED/NO`。状态 JSON、预检投影和事件日志出现任何矛盾时，先保留旧证据并进入 `RECONCILIATION_REQUIRED/NO`。
