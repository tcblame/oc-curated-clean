# Character Anchor 与寻常人间视觉流程桥接

Character Anchor 只负责身份资产治理：角色锚点卡、批准身份参考图、允许变化、负面漂移摘要、版本和用户反馈。进入 `OC_Twilight_Observer` 后，它不负责生成第二份完整 Prompt，也不调用通用 `imagegen` 或自己的默认模型路线。

## 映射到 TaskSpec

| Character Anchor 输出 | TaskSpec 去处 | 规则 |
| --- | --- | --- |
| 身份快照、长期不变量 | `prompt_design.subject` | 只写当前画面需要的身份事实，不复制整张 expanded prompt |
| 批准身份图 | `production.references` + `request_contract.required_references` | 角色职责使用 `identity-reference`，按上传顺序登记 |
| 允许变化 | `request_contract.changes` 或 `prompt_design.subject` | 只允许当前任务声明的服装、姿势或表情变化 |
| 负面漂移摘要 | `prompt_design.avoid` / `high_risk_boundaries` | 只挑当前可审核的高风险错误，不倾倒整份负面词表 |
| 锚点版本、来源和哈希 | `provenance.assets` / `approval_evidence` | 属于执行元数据，不发送给模型 |

## 身份参考图边界

一张身份图只控制身份、脸型、发型、批准服装或身体比例中明确声明的部分。必须填写 `prohibited_inheritance`，禁止模型顺便继承身份图的背景、动作、构图、文字或不相关道具。需要动作、场景或几何时，另传对应 `action-reference`、`scene-reference` 或 `geometry-guide`，每张图保持单一主要职责。

项目已有的“AI同意”和“用户同意”状态优先于 Character Anchor 的通用 `approved` 标签。AI 审核通过不等于用户接受；拒绝图只能在用户明确授权时作为 `edit-target` 修正目标，不能作为身份正例。

## 唯一路由

Character Anchor 输出结构化身份摘要后，统一交给：

```text
TaskSpec → 视觉工作流.py --prepare → PromptPackage → AI-PAI multipart → 独立像素审核
```

禁止同时拼接 Character Anchor `expanded_prompt`、通用 `imagegen` schema 和项目 `render_prompt()`。项目内最终发送给模型的文本只有 TaskSpec 编译结果。
