---
name: visual-production
description: 在 OC_Twilight_Observer 中整理生图提示词、生图、复刻漫画、修改或审核图片时，将自然语言需求、已有提示词或 TaskSpec 整理成完整、可审核的画面提示词，保留身份、动作、版式与原文，并按项目视觉工作流执行；不适用于项目外的普通图片生成。
---

# Visual Production

本项目图片生成与编辑默认使用内置 `imagegen`，按 `OC_Twilight_Observer/04_制作/原生生图显式路线.md` 保存真实调用；这是用户 2026-11-14 的正式决定，不再另问是否选择原生。简单插画保存一份自然语言 Prompt，多格结构以 TaskSpec 为设计真源。用户明确指定 AI-PAI 时才编译 PromptPackage 并使用接口工作流；不伪造其回执，不叠加第二份完整 Prompt。

## 何时使用

用户提到自然语言画面需求、提示词润色、生图、编辑图片、四格/多格、参考图、模型原图、PromptPackage、TaskSpec、像素审核或视觉资产时，先确认当前目录是否包含 `OC_Twilight_Observer/AGENTS.md`。包含时使用本 Skill；项目外的图片请求才转给通用 `imagegen`。

## 自然语言需求先整理成画面

在已对齐的任务范围内，自动把用户的口语需求或现有 Prompt 整理到可发送程度，不要求用户先写分镜、TaskSpec 或专业镜头词。只要在编写或改进提示词，先读 [自然语言需求到画面提示词](references/自然语言需求到画面提示词.md)，用其中的关系写法、头发轮廓控制和需求回查；不用把整份指南附到 Prompt。

- 优先锁住用户给定的人物、主要动作、关系、人数、版式和逐字文字，再补足必要的镜头、接触关系、光影与材质。美术细节服务主要画面，不覆盖原要求；复刻缺原作时不凭标题编剧情。
- 人物头发先确定总轮廓、发束归属与走向，再写局部发丝；按身份和风力区分自然收束、随风摆动及明确要求的夸张发型，不把“精细发丝”当作自动增大发量的指令。
- 原生单幅／单格页每页一份完整自然语言 Prompt，多页分别可发送；多格仍以 TaskSpec 为设计真源，实际发送文本是它的投影。已有 Prompt 在未调用的新版本中改写，原调用事实不覆盖；只优化文字时不生图、不建资产或运行执行流程。
- 发送前逐项回查用户需求与本次易错关系。交付可直接使用的完整文本，不用一串“建议加上……”让用户自行拼装；执行元数据与模型画面文字分开保存。

## 默认原生入口与显式接口路线

进入项目后先读：

1. `OC_Twilight_Observer/AGENTS.md`
2. `OC_Twilight_Observer/04_制作/模板/Codex视觉生产执行提示词.md`
3. 默认路线读 `原生生图显式路线.md` 与当前自然语言 Prompt / TaskSpec、授权和累计调用记录；仅显式接口路线读取 `视觉生产策略.py` 的 Provider/模型/预算

默认原生调用使用实际可用的内置 `imagegen`，遵守通用 imagegen Skill 的工具要求与项目的身份、参考披露、预算和用户裁决规则；不执行 AI-PAI `--run` 补记结果。以下 CLI、multipart、预检、状态和测试章节仅适用于用户明确指定的 AI-PAI 接口或其存量任务。该路线只编辑源 TaskSpec，再运行项目解释器：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  /home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/视觉工作流.py \
  --spec <TaskSpec绝对路径> --prepare
```

`--prepare` 只编译和校验，不联网；只有用户已经授权执行时才使用 `--run`。已有结果先用 `--status`、`--resume-download` 或 `--review-file` 恢复，不能换版本绕过状态或预算。

## 单幅插画与漫画分流

写本次画面规格前，先读 [精选文字经验](references/精选文字经验.md) 的证据层级和与本次相关的一两节：构图/光影/静景/互动/材质/道具功能用于正面设计，肢体/镜像/动物/状态/对白用于相关难点检查。普通未选作品也可提供正面做法，按本次用途提取，不用精选分数替代判断。按真实图片 ID 用 `python3 tools/experience_query.py --image-id F00070` 从仓库根目录核对文字，不默认打开图片；任务禁止看图时只用文字。历史 `lesson` 不直接成为新任务硬要求，未入选不代表错误；“仍只作为思路”的方法不加入强制预检，也不称已提高稳定性。只把本次采用的可见关系写进唯一 Prompt / TaskSpec，不附整个经验库。

创作、改编或复刻连续漫画时，先用 [comic-story-production](../comic-story-production/SKILL.md) 完成故事节拍和页表，再在本 Skill 处理实际视觉生产。页数由故事和用户要求决定，不为凑四格或执行额度缩成梗概；详细单格整页串联是当前日常喜剧风格的优先方案。此路由不改变复刻已指定的页数、格数与版式。

连载或长篇先核对项目已有的剧情线、人物目标、伏笔和前后状态，再逐场景形成页表；不把整部长篇直接交给单页画面模板。共享本 Skill 的身份、提示词和生成流程，不为篇幅复制执行入口，也不自动把现有漫画项目迁入其他故事 Skill 的文件格式。

用户要单幅日常插画，尤其暖光、偏绘画质感、参考本轮“窗边早餐/银杏长椅”效果时，先读 [单幅暖光日常插画](references/单幅暖光日常插画.md)，按场景动作、构图光影、参考职责、身份约束四层准备；其中附两份已认可的完整原始提示词。不要为了简短丢要求，不堆流程词和历史否定词，不把单幅强行改成四格。模板只是经过认可的写法参考，不保证模型结果或原生 4K，也不修改 Canon。

多格漫画按需读 [漫画叙事与连续性](references/漫画叙事与连续性.md)：在完整节拍基础上安排读序、有目的的景别、自然对白、气泡归属和跨格状态。附 S010 双格设计片段，明确不可直接运行、不可重启旧任务；无字任务不加对白。仍用现有 `zh-comic-v2` 字段，不叠加第二份 Prompt。三视图和已有图编辑继续走下面的对应类型流程；漫画编辑同时遵守原有 preserve/changes 范围，不为镜头变化重构底图。默认内置 imagegen，遵守原生路线文档及预算/审批边界；其他服务须由用户明确指定。

作者明确要求单页自由分格、尚未指定各格时，可读 [页级漫画简报](references/页级漫画简报.md)，显式使用 page_brief 可选入口；原逐格模式不变，不使用假 P1 代表整页。

漫画设计时同时参考 [漫画编辑简报模板](references/漫画编辑简报模板.md)：先明确普通叙事或用户指定的元漫画机制，再按必要初态、操作接触和完成结果写短简报；模板不是第二份 Prompt，不替代当前 TaskSpec 字段、参考职责、工具路线、预算或审批。格数、机位与细节服务本次叙事，不将实验偏好作为所有漫画的固定默认。

场景控制与背景复用先读[场景背景复用提示词](../../../OC_Twilight_Observer/04_制作/模板/场景背景复用提示词.md)：从实际需要的一张空景母版开始，不强制三/四机位整板。区分纯文字复用描述、同机位母版编辑、新机位独立验收；世界方位与屏幕位置分开，未见区域不能判为通过。不要把模板当成精确相机、三维或像素锁，也不自动调用模型补齐机位。

已授权制作多页漫画、且同一地点需要连续时，把场景复用纳入页表准备：先选用已有合适母版，没有才建立实际所需机位；逐页真实上传对应母版并写清职责，不只重复同类房间描述。固定背景、人物身份来源与逐页道具状态分开，独立页面不默认以上一张成图接龙。用户明确要求纯文字时仍只用文字并说明漂移限制；只要故事或提示词时不启动生图。候选母版的AI判断与用户批准分别记录。具体分工及单机位试用边界见上述模板。

## 引用模板与资产（按当前路线）

1. **按类型套模板**：读 [references/生图写法手册.md](references/生图写法手册.md) 对应类型（多格漫画 / 三视图 / 改已有图 / 新场景）。需要原样本时 `04_制作/工具/提示词范例检索.py --type 多格 关键词…`。
2. **固定的东西用台账 ID**：`04_制作/工具/世界台账.py find 卧室` 找到已有的人物、服装、地点、物件，在 `prompt_design.assets` 写 ID；参考图和画面描述自动带上，不要自己重写一个房间。只整理提示词时引用已有设定，不创建资产；进入已授权的项目资产制作时，新地点/物件先说明设定联系，再用 `世界台账.py add` 登记为 provisional并准备其参考。
3. **带入已核验的反馈**：显式接口看 `--prepare` 输出的 `lessons`；原生路线读当前任务记录及相关文字经验，不为补记而运行接口编译器。只将与本次相关的反馈改成可见关系，区分用户要求、AI疑点和未经验证的改法。

用户对图说“可以/不对”时，当轮写裁决 JSON 执行 `--user-feedback`；可在裁决里加 `"lesson": {"rule": "下次怎么做", "tags": [...]}`，经验表会自动记下这次的原话。

## 参考图必须保持独立

当 `production.references` 有两张或以上图片、而源规格没有显式填写 `mode` 和
`method` 时，工作流会自动归一化为：

```text
workflow_id = new-canvas
mode = edit
method = reference-multipart
```

这条路线调用 AI-PAI `/images/edits`，按 `production.references` 的顺序把每张
文件独立重复放入 multipart `images` 字段。它不会先运行 `构建参考板.py`，也不会
把多张来源压成一张上传。明确指定 `mode=generate` 的旧任务仍只允许一张参考图；
多张来源会在联网前报错并要求切换到 `reference-multipart`。参考板只可用于旧历史
包或明确授权的特殊能力探针，并且必须标明是本地输入载体。

`edit-existing` 仍要求第一张是 `edit-target`；`reference-multipart` 不得声明
`edit-target`。Provider 能力档案的多参考稳定生产上限仍是未验证状态；选择独立
multipart 只保证输入没有被本地拼接，不把一次探针成功当作稳定生产保证。

## 提示词编译原则

显式接口路线的新多格任务默认使用 `zh-comic-v2`：保留结构化场景、镜头、空间与连续性事实，去重绑定分格和约束类型，并保留文字次数/页面作用域。显式 `zh-comic-v1` 与历史布局保持兼容；旧任务需要修正时创建新版本并显式选择 v2，不改旧生产包。原生单格漫画页和单幅插画保存一份自然语言写法，不为了简短丢弃用户要求，不先进入下面的接口编译流程。

在显式 AI-PAI 接口路线中，TaskSpec 是唯一设计真源，`视觉工作流.py` 是唯一发送文本入口；该路线的新任务把经过确认的内容放在 `prompt_design`，由编译器输出自然语言，不把下面的 JSON 直接发给模型。原生多格可复用结构化设计，但实际工具输入仍是一份自然语言 Prompt，真实调用记录归原生路线，不伪造接口状态：

- `subject`：身份、数量、比例、外观、服装、配件；
- `scene`：地点、时间、背景锚点、光线、色彩和氛围；
- `world_context`：世界 ID、当前任务需要的 Canon 规则、禁止漂移和 Canon 文件来源；默认投影“寻常人间”的和平、当代、低魔边界；
- `scene_binding`：稳定地点 ID、地点状态、地点卡、空间圣经和批准场景板；
- `space_geometry` / `camera`：平面、固定结构、屏幕锚点、180 度摄影轴、消失点、光源、机位、朝向、镜头和景别；
- `continuity`：跨格不变量、状态链、逐格状态；
- `text`：逐字画内文字、载体、分格和位置；
- `avoid` 与 `high_risk_boundaries`：只写 3–5 个会阻断验收的具体错误；
- `reference_coverage_gaps`：参考图无法覆盖的拓扑、挂点、开合、手性或深度关系；阻断缺口会在准备阶段停止任务；
- `iteration`：编辑/重试时记录 baseline、单变量 ID 和回归检查；超过三张参考图用 `reference_evidence` 解释新增证据；
- 参考图职责写在 `production.references` / `request_contract.required_references`，每张图只承担一个职责，并填 `prohibited_inheritance`；
- 编辑任务必须分开写 `edit-target`、`KEEP UNCHANGED` 和 `CHANGE ONLY`。

编译结果按“最终画面 → 构图与风格 → 参考图职责 → 保持/修改 → 主体与场景 → 连续性 → 分格画面 → 关系/锚点 → 原样文字 → 高风险边界 → 具体排除项”组织。它不加入接口、哈希、KB、预算、供应商或审核过程。旧 TaskSpec 没有 `prompt_design` 时保持旧文本布局，确保历史包可恢复。

真实样本的参考图角色和失败边界见 [references/真实提示词模式.md](references/真实提示词模式.md)。遇到发根、中线、手性、挂点、遮挡或跨格状态等关系问题，优先改变参考输入或几何载体；不要只追加同义否定词。

结构化 Prompt 会按 `WORLD CONTEXT`、`SCENE BINDING`、`SCENE`、`SPACE GEOMETRY`、`CAMERA` 等独立段落输出。approved 地点必须能找到地点卡与空间圣经；默认还要绑定实际上传的 `approved_plate`。新机位用 `scene-reference`；同机位编辑可把该母版作为首张 `edit-target`，但必须显式使用 `edit-existing` 路线并匹配 `request_contract.baseline_path`。明确只用地点文字时，对匹配的地点资产设置 `reference: false` 且不填写 `approved_plate`，继续核对实际参考清单和批准证据；纯文字生成的实际清单必须为空。不要通过降级地点状态、漏填引用或改动批准记录来绕过校验。

provisional 地点可以在本项目后续任务中复用，但不能冒充 approved 地点。新地点只有在 `scene_binding.allow_new_location_scaffold=true` 时才会在 `--prepare` 阶段创建长期保留的 provisional 资产并登记到地点注册表；它不会自动升级为 Canon。

## Character Anchor 与通用 Skill 的边界

Character Anchor 只提供当前批准身份、参考图路径、锚点版本和负面漂移摘要；不得把它的 `expanded_prompt` 再拼进最终 Prompt。通用 `imagegen` 的内置工具要求同样适用于本项目默认原生路线；项目内由本 Skill 保留设计、参考披露和真实记录。原生路线仍遵守身份参考、批准、停止条件及用户裁决，不执行 AI-PAI `--run`，不伪造其状态回执。项目内不同时运行三套 Prompt 编译器。

## 交付与验证

显式接口准备后检查生产包中的 `生产提示词_*.txt`、`PromptPackage_*.json` 和 `生成预检_*.md`，确认参考图顺序、职责、文字和 hard 检查一致。Skill文字或元数据修改验证 frontmatter、引用链接与代表性需求的实际改写结果；文字验收不等于成图效果验证。编译器、规格或执行代码变更按影响范围运行相关测试；涉及全流程时使用项目环境收集：

```bash
cd /home/tcbl/oc/OC_Twilight_Observer
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest --collect-only -q -p no:cacheprovider \
  04_制作/工具/test_*.py 04_制作/工具/测试*.py 04_制作/工具/自助生图/测试/test_*.py
```

真实模型调用、原图审核和用户裁决仍遵守项目 AGENTS；本 Skill 不把一次成功探针宣称为稳定能力。需要全流程回归时，收集后实际执行：

```bash
cd /home/tcbl/oc/OC_Twilight_Observer
files=$(find '04_制作/工具' -maxdepth 1 -type f \( -name 'test_*.py' -o -name '测试*.py' \) -print; find '04_制作/工具/自助生图/测试' -maxdepth 1 -type f -name 'test_*.py' -print)
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m pytest -q -p no:cacheprovider $files
```
