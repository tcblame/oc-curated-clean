# 视觉生产提示词规范与子 Agent 协议

## 目的

本文件把视觉生产拆成四个可验证的部分：

1. 父 Agent 负责调度、用户决策、状态和错误闭环；
2. Prompt 编译 Agent 负责读取当前项目文件，编译本轮生图方案；
3. 生图执行 Agent 负责按方案调用工具并保存原图；
4. 独立 fresh-context 审核 Agent 只读取模型原图和用户批准功能卡，完成像素复核。

Personal KB 只负责历史记忆的检索、记录和更新。它不替代当前设计，不直接生成 Prompt，也不替用户做审美或需求决策。

## 一、提示词规范

### 1. Prompt 的目标

Prompt 必须优先说明最终画面和成功条件，而不是堆叠过程指令。正式 Prompt 只保留图像模型需要理解的内容：

* 当前画面目标和叙事功能；
* 人物、物件、地点和状态的必要信息；
* 参考图的明确角色；
* 镜头、构图、空间关系和材料；
* 本轮少量高风险边界；
* 画内文字的准确内容、载体和归属。

以下内容不得发送给图像模型：

* Personal KB 的完整检索结果；
* retrieval ID、预检状态、日志路径和 closeout；
* 未验证的猜测；
* 全部旧失败 Prompt；
* 与本轮无关的历史禁令。

### 2. 固定结构

复杂任务优先使用以下顺序：

```text
USE CASE
REFERENCE ROLES
GLOBAL GOAL
DESIGN SPECIFICATION
CAMERA AND COMPOSITION
CONTINUITY STATE
PANEL OR VIEW DETAILS
HIGH-RISK BOUNDARIES
AVOID
```

同一要求只写一次。先写正向结构、动作和目标，再写少量避免项。不能通过不断追加同义否定词解决一个本来需要参考图、结构图或换执行载体的问题。

### 2.1 目标锁

Prompt 编译前必须先得到当前的 `USER_GOAL`、`APPROVED_DIRECTION`、`NON_GOALS`、`SUCCESS_TEST` 和 `USER_APPROVAL_EVIDENCE`。用户只说“继续”时，默认沿用已确认目标；如果上一版被退回或目标路线发生变化，必须重新确认目标句，不能把旧功能卡或旧 Prompt 当作用户批准。

目标锁是执行层契约，不是图像模型的元提示。`PromptPackage.design_spec` 保存目标摘要，`binary_checks` 保存可见成功测试；`KB_EVIDENCE_STATE`、`RECORD_ACTION` 和用户裁决证据保留在预检与项目记录中。任何未确认目标、冲突目标或无证据目标都应返回阻塞。

### 3. 模型通用字段骨架

Prompt 编译 Agent 可使用以下字段作为起点；字段不是固定长文，缺少必要信息时才补充，已有详细需求时只做整理：

```text
Use case: <illustration-story | product-mockup | stylized-concept | ...>
Asset type: <本次交付物>
Primary request: <用户真正要看到的结果>
Input images: <Image 1: role; Image 2: role>
Scene/backdrop: <环境和空间>
Subject: <主体与稳定身份>
Style/medium: <媒介和渲染方式>
Composition/framing: <镜头、视角、画面分配>
Lighting/mood: <光线和情绪>
Materials/textures: <材质和表面>
Text (verbatim): "<必须原样出现的文字>"
Constraints: <必须保持或只允许改变的内容>
Avoid: <少量高风险漂移>
```

编辑任务必须明确 `change only X; keep Y unchanged`。每次编辑迭代都重复关键不变量，避免模型逐轮漂移。修改时优先只改变一个变量，并在下一轮审核后再决定是否修改第二个变量。

### 4. 不使用“高智能”魔法词

“你是高智能生图 AI”“你是顶级艺术家”等身份描述不会增加图像模型的三维能力。可以给 Prompt 编译 Agent 一个明确的工作角色，但图像 Prompt 应使用可观察的目标、关系、参考输入和验收条件。

### 5. 上下文和参考图预算

当前阶段采用以下初始约束：

* 图像模型只接收与本轮有关的 Prompt，不接收项目日志和长篇审计文本；
* 参考图优先控制为身份、设计／物件、目标编辑三类，并明确每张图的唯一职责；
* 高风险避免项先控制在少量核心边界，重复要求合并；
* 复杂结构优先通过模型可见的参考图、拓扑板、动作板或几何输入表达；
* 发现 Prompt 主要由否定条件组成时，先重新设计方案，不继续加词。

详细需求不应被编译 Agent 擅自扩写成新的角色、物件、品牌、配色或剧情。需求简单时可以补充真正有帮助的镜头、构图或布局；需求已经具体时只整理结构，不增加创作内容。

### 6. MODEL_PROMPT_PROFILE

每个实际调用的模型或代理路线都应维护一份简短档案：

```text
MODEL_PROMPT_PROFILE:
  model_name:
  provider_or_route:
  prompt_language_and_style:
  detail_tendency: short | structured_long | unknown
  max_practical_reference_images:
  edit_and_mask_semantics:
  text_rendering_level:
  precise_geometry_limitations:
  tested_cases:
  last_verified_at:
```

没有真实回放证据时，`detail_tendency` 必须写 `unknown`，不能因为其他模型偏好长 Prompt 就直接继承其规则。

长 Prompt、重复否定、互相冲突的参考图和把失败图当正向参考，都会稀释模型注意力。图片输入可能增加上下文成本，但通常不是唯一根因；任务规格、参考覆盖、模型路线和审核错误也必须分别排查。

### 7. 图片身份与传输成本

同一逻辑任务内，绝对路径、文件大小和修改时间未变化时，复用已有文件登记，不因普通引用、上下文压缩、审核重试或再次打开文件而重新计算/验证 SHA-256。SHA-256 只在首次登记且需要跨 Agent/任务/会话交接、确认面板来源、最终归档/正式交付、文件元数据变化或身份冲突时计算；已有值直接引用，用户回复默认不展示。

同一张图片只指定一个完整读取负责人。父 Agent收到路径、尺寸、必要时的身份凭据、结构化结论和证据坐标后，不再完整读取同一图片。子 Agent最终回执必须符合 `04_制作/协议/视觉生产/AgentImageReceipt.schema.json`，只允许 `image_path`、`purpose`、`dimensions`、`verdict`、`hard_checks`、`soft_notes`、`evidence_coordinates`；不得回传 Base64、图片块、完整工具图片回执、原始图片数据或大段日志。首次回执完全没有图像内容时最多做一次有记录的传输恢复，成功后不再重读。诊断裁切只针对具体硬验收项，每张只传递一次。

模型 API 若因每次独立请求而重新上传参考图，属于接口输入成本；它不能通过子 Agent 上下文隔离消除，也不应与 Agent 之间重复回传同一图片混为一谈。

### 7.1 运行时消息 gateway

上述回执规则只有接入运行时消息边界后才是硬约束。使用项目内
`04_制作/工具/视觉消息网关.py` 作为 Codex app-server 的 stdio proxy：

```text
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  /home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/视觉消息网关.py \
  -- codex app-server
```

也可以直接运行项目包装器
`04_制作/工具/启动视觉消息网关.sh`；若 `codex` 不在 PATH，先设置
`CODEX_RUNTIME_BIN` 为实际 runtime 可执行文件。

网关从父 Agent 发往 runtime 的 JSONL 默认拒绝 `input_image`、图片块和 Base64；
从 runtime 发往父 Agent 的 `view_image` 事件直接丢弃，其余图片载荷拒绝。子
Agent 专用最终通道可加 `--child-final --require-child-receipt`，只转发
`AgentImageReceipt.schema.json` 的七字段摘要。拒绝和丢弃只在 stderr 写计数摘要，
不写入原始消息。模型 API 的参考图上传仍由模型请求本身负责，不能通过该网关伪造
成零输入成本。网关同时识别 Codex app-server schema 的驼峰字段和事件名，包括
`localImage`、`imageView`、`inputImage`、`imageUrl`、`dataBase64`、`deltaBase64`。

当前安装的 Codex runtime 是外部二进制；未通过此 proxy 启动的直接 runtime 不能
声称已受到项目规则保护。

## 二、三维设计模块

涉及三视图、开合、内部结构、爆炸图、铰接、缝合、分层或制造拓扑时，Prompt 编译 Agent 必须先完成以下设计字段，再写图像 Prompt：

| 模块 | 必须明确的内容 |
| --- | --- |
| 组件拆解 | 外壳、内衬、隔层、铰链、肩带、五金和支撑面 |
| 稳定命名 | 每个真实组件只使用一个稳定 ID，不用多个近义名称 |
| 坐标系 | 产品左右与画面左右分开；明确前后、上下、内外 |
| 拓扑关系 | 父子总成、连接边、承重点、覆盖关系和回装关系 |
| 自由度 | 允许的转动或移动范围，以及明确禁止的自由度 |
| 可见性 | 当前机位能看到哪些面，哪些结构被遮挡或不可见 |
| 状态变化 | 本轮只允许发生的开合、位移、拆分或动作变化 |
| 结构载体 | 参考图、剖面、拓扑板、三维 blockout 或编辑输入 |
| 验收项 | 组件数量、连接点、层级、方向和产品完整性 |

如果关系只能靠文字描述，必须标记 `REFERENCE_COVERAGE_GAP: YES`。同一结构失败家族连续两次后，设置 `PROMPT_ONLY_ALLOWED: NO`，改用确定性几何或分阶段执行，不再继续堆叠 Prompt。

## 三、PromptPackage 输出协议

Prompt 编译 Agent 不直接把长文本交给执行 Agent，而是输出一个结构化包：

`PromptPackage` 不再是文档中的示意对象。每份包必须符合
`04_制作/协议/视觉生产/PromptPackage.schema.json`，模板见
`04_制作/模板/PromptPackage模板.json`。客户端会校验 schema、已登记的文件身份/绑定值、当前 scope fingerprint、Prompt 精确文本、批准功能卡、参考图顺序／角色、执行载体 artifact 和二元验收项；首次绑定或状态变化时计算 SHA-256，未变化时沿用登记，不因每次恢复重复计算。存在阻塞性 uncertainty 时禁止调用。

父 Agent 还必须建立符合 `04_制作/协议/视觉生产/MemoryApplication.schema.json` 的 `MemoryApplication`。模板见 `04_制作/模板/MemoryApplication模板.json`。任何 `used-fix` 必须同时映射：当前磁盘证据、实际执行载体、修改前 artifact/hash、修改后 artifact/hash、生成后二元验收项。修改前后哈希相同，或连续两次同失败家族后载体 fingerprint 未变化，禁止递增版本。

任务必须绑定符合 `04_制作/协议/视觉生产/RetrievalReceipt.schema.json` 的真实检索回执。客户端不仅比较 retrieval ID，还会核对已登记的回执身份、`created_at` 新鲜度、`repo`、`branch`、当前 scope anchors 覆盖和 hit 的 `freshness_state`；首次绑定或回执变化时计算 SHA-256，未变化时直接复用。未采用 hit 可以是 stale／needs_recheck；任何 `used-*` 只允许引用 `freshness_state=fresh` 的 hit。

`MemoryApplication.pre_generation_assertions` 是调用前的通用内容门禁，规则数据放在项目实例中，客户端不硬编码某个物件。当前支持对 `image_prompt` 执行 `forbid-literal` / `require-literal`；每条断言必须指向本轮已采用且 fresh 的 `source_entry_id`。

`fresh` / `fresh_worktree` 表示当前证据可以应用；`diverged` / `needs_recheck` 只表示历史线索仍待复核。后两者不能直接产生 `used-decide`、`used-fix` 或 `used-write`，也不能覆盖当前用户目标。记录含义未变时刷新证据，含义改变时旧记录标记 `superseded` 并链接新记录，禁止用同义新条目掩盖旧失败。

执行 Agent 只读取该包、参考图清单、当前预检路径和工具说明，不读取主会话历史，不自行扩大需求，不自行改写设计目标。

## 四、父 Agent 与子 Agent 边界

### 4.1 调度预算、角色登记与去重

* 默认不创建子 Agent；父 Agent能直接完成的简单读取、单文件修改和单次验证，不得委派。
* 所有子 Agent必须由父 Agent直接创建、复用或停止；子 Agent不得擅自改变任务目标或扩大范围。
* 创建前父 Agent必须登记唯一角色、目标、读取范围、写入范围、输出格式、完成条件和依赖。角色相同、目标相同或写入范围冲突时禁止创建；读取范围高度重叠时改为顺序执行或由父 Agent提供摘要。
* 视觉生产最多只在确有必要时使用 Prompt 编译、执行、生图后独立审核三种角色；同一角色只能有一个负责人。
* 每个子 Agent使用 `fork_turns: none`。父 Agent只传递当前任务所需路径、用户决定、可验证证据和最多 1–3 条筛选后的 KB hint；不传完整聊天、旧会话 JSONL、完整 RAG、旧失败 Prompt 或原图 Base64。
* 子 Agent按登记的目标设置相称的工具预算和停止条件；返回内容只保留结论、证据路径、阻塞项和下一步，不得把完整工具输出、图片数据或大段文件内容回传。达到登记的停止条件必须停止并向父 Agent报告。
* 普通 Agent只接收父 Agent筛选的 1～3 条 KB hint；若确有跨项目、跨阶段、零命中扩展或冲突分析需求，父 Agent可把一个子 Agent明确登记为只读 `kb_scout`，由它自行检索并返回 `personal-kb.scout-brief/v1`。不得传递完整聊天、旧会话 JSONL、完整 RAG、旧失败 Prompt 或原图 Base64。
* 大文件、JSONL、技能文件和原图必须指定唯一读取／复核负责人；其他 Agent不得重复完整读取。`view_image(detail: original)`只允许交给明确的像素审核负责人。登记未变化的图片身份直接复用，不重算 SHA。
* 父 Agent不得通过重复 `list_agents`、`wait_agent` 或整段日志读取来轮询；收到完成、阻塞或撤回信号后立即停止对应 Agent。

每个逻辑任务必须在预检或任务记录中保留最小登记：

```text
AGENT_APPROVAL_SCOPE: <用户明确批准的逻辑任务>
AGENT_TASK_REGISTER: <agent_id | unique_role | objective | read_scope | write_scope | done_when | status>
```

上述内容属于提示词级协议。若调度工具支持上下文隔离、输出长度或停止条件参数，父 Agent应按登记表设置相称参数；不以固定数量或固定轮次替代任务判断。

### 父 Agent

* 读取用户当前决策和项目状态；
* 决定检索范围和执行者；窄范围由父 Agent检索，跨项目／跨阶段或高上下文压力可授权一个只读 KB scout；
* 负责筛选父 Agent或 KB scout 返回的历史线索，并只向普通子 Agent传递 1～3 条已筛选的 KB hint；
* 创建任务包和预检状态；
* 根据审核结果决定继续、修改模板或更换执行载体；
* 负责 KB 采用分类、长期写入和 closeout。
* 对本轮已有可观察结果的采用项写入 retrieval/hit 精确关联的 KB outcome event；不得让执行 Agent 在像素审核前猜测结果。

### Prompt 编译 Agent

使用 `fork_turns: none`，读取父 Agent 指定的当前文件和项目模板，完成设计分解并生成 `PromptPackage`。它默认不得自行运行 Personal KB 脚本；若父 Agent把它明确登记为 `kb_scout`，则只能按只读 scout 合同检索，返回 brief 后再由父 Agent决定采用。历史线索必须和当前 Canon、资产和预检证据核对。

它只能负责 Prompt 设计与结构化输出，不得重复执行父 Agent已经完成的需求调查，不得创建其他 Agent，不得自行扩大读取范围。

### 生图执行 Agent

使用 `fork_turns: none`，读取 `PromptPackage`、`MemoryApplication`、参考图角色清单和当前预检，调用已授权的 CLI／API并写入运行事件。它只确认文件交付、格式和已有身份登记；首次绑定或文件状态变化时才记录/复核哈希，不负责最终像素通过结论。没有模型原图时不得声称画面生成成功。

它只能负责一次已登记的执行任务；不得重新编译 Prompt、重复读取全部项目资料或启动审核 Agent。

### 独立 fresh-context 审核 Agent

使用 `fork_turns: none`。父 Agent 只能给它两类视觉上下文：模型原始图片、用户批准功能卡；不得提供 Prompt、PromptPackage、MemoryApplication、KB 命中、旧评分、生成意图或失败方案。审核 Agent 先做五秒功能／affordance 盲审，再逐项回答功能卡二元问题，只能引用原图可见像素。它必须区分当前任务的 `hard` 与 `soft`：只有适用 `hard` 项不是明确“是”才返回 `blocked`；`soft` 项失败仍需记录为质量问题，但不阻断 `overall-usable`。`strict` 才将全部适用项视为阻断条件。父 Agent不得用 Prompt 合规、平均分或局部符号覆盖真正的硬失败。

## 五、错误闭环

```text
调用前写 planned
→ 调用结果写 generated / API_ERROR / INVALID_OUTPUT
→ API_ERROR 先区分 no_http_response / http_error / invalid_payload / download_error
→ 独立审核 Agent 只看原图和批准功能卡并填写二元验收
→ 记录可见症状和证据
→ 按 REQ / SPEC / REF / MODEL / REVIEW / API 归因
→ 父 Agent 根据用户决策选择修复层
→ 生成新的 PromptPackage 版本
→ 重新执行并保留 parent_run_id
```

每次失败先进入项目证据，不能只留在聊天中。AI 负责整理可见症状、根因假设和下一步建议；用户只确认错误、修正方向和是否纳入长期记忆。

API 运行事件至少保留以下不含密钥和原始图片数据的字段：`http_response_received`、`status_code`、`response_body_byte_count`、`response_content_type`、`error_type`、`error_code`、`error_param`、`safe_error_detail`、`retryable`、`prompt_sha256`、`reference_sha256` 和 `request_id`（服务提供时）。其中 Prompt/参考图哈希在首次登记或输入发生变化时计算，重试和同一输入复用已有值；没有 HTTP 响应时也必须写一条事件，`http_response_received: false`，不能因为没有状态码就丢失错误。

如果调用路线返回 `revised_prompt`，运行事件同时记录原始 Prompt 的版本／摘要与修订 Prompt 的版本／摘要。API 文档中的错误码、安全拦截阶段和响应正文不得只在终端显示；正文默认不原样落盘，需保存经过脱敏的结构化字段和字节数。

同一失败家族连续两次时，不允许只增加 Prompt 文本。下一版本必须改变参考输入、几何／动作载体、生成模式、任务拆分或模型路线中的至少一项。

## 六、模板优化规则

模板不会因为每次失败就无限变长。修复按照范围分层：

* 只适用于当前镜头的修正，写入当前 Prompt；
* 同类任务反复出现的结构问题，写入三维设计模块；
* 所有视觉任务都适用的规则，写入通用规范；
* 尚未验证的猜测，只写项目错误记录，不进入长期模板。

每次模板修改都必须增加版本号、修改原因、预期改善和回放案例。至少用当前已知失败案例重新检查，确认没有修好一个条件却破坏另一个条件。

模板优化的目标是提高正确率和错误可解释性，不承诺每一版都单调变好。模型具有随机性，必须依靠固定验收项和代表性案例回放判断是否真的改进。

在重写前可由独立检查器分别检查：真实矛盾、重复约束、参考图角色冲突和验收项缺失。没有发现具体问题时不强制重写；检查结果通过结构化字段交给父 Agent，再决定是否生成新的 PromptPackage。

## 七、提示词资料的使用原则

外部资料可以帮助确认通用原则，但不能直接复制网络上的整段 Prompt。当前采用的原则是：目标优先、成功条件明确、保留真正的硬约束、删除重复指令和无关工具、每次做小范围修改并用真实案例验证。

本次已实际核对 OpenAI 官方图像生成／视觉指南、OpenAI Cookbook 和 Google Imagen 官方指南；结论与链接见 `视觉提示词网络研究记录_20260803.md`。这些资料用于确认通用原则和接口字段，不替代当前代理的实测。针对具体模型仍须先确认模型、输入格式、参考图能力和真实失败样本，再做小规模对照测试。

## 八、关联文件

* `视觉生产提示词编译.md`：模型 Prompt 的内容编译规则；
* `Codex视觉生产执行提示词.md`：父 Agent 的执行门禁和状态流程；
* `视觉KB预检.md`：每次生成的记忆核验、硬门禁和像素验收；
* `视觉生图失败归因与换路.md`：失败责任层和换路条件；
* `KB记忆与视觉生产分层.md`：Personal KB、当前执行层和验收层的职责边界；
* `视觉提示词网络研究记录_20260803.md`：公开一手资料、适用边界和研究结论。
