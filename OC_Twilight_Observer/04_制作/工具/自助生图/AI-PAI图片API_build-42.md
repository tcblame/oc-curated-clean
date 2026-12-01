# AI-PAI 图片 API 接口说明（build-42）

> 来源：用户于 2026-07-26 直接提供的开发者工作台 API 文档。本文只记录接口，不保存真实 API Key。

## 1. 服务与鉴权

* **服务标识**：AI-PAI API 中转站，build-42。
* **Base URL（当前默认）**：`https://aipais.de/v1`
* **鉴权头**：`Authorization: Bearer YOUR_API_KEY`
* **内容类型**：JSON 请求使用 `Content-Type: application/json`。
* **密钥边界**：真实 Key 只能进入仓库根目录已忽略的 `.env.private/.env.local` 或单次命令进程，不得写入本文、Prompt、预检、日志、Git 或终端输出。

## 1.1 余额与扣费核对

每次模型请求由适配器默认在 POST 前、POST 后各调用一次 `GET /v1/balance`。原始响应正文永不落盘；本地只保存状态码、字节数、脱敏错误和本地扣费结算记录。若能从余额前后差值或响应中的 `cost/charge/debit` 字段得到单张扣费，结算会写入任务旁的 `*_余额审计.jsonl`。

`quality_cost_threshold` 默认是 `0.02`（人民币）。只有实际单张扣费严格大于该值时，结算记录才释放余额/扣费数值，并把全局质量门禁设为“后续不再发送 `quality=high`”；未超过或无法核对时不释放余额正文，也不因此跳过独立像素审核。该门禁只影响供应商 API 的 `quality` 字段，不影响项目的 `quality_bar` 和审核流程。

## 2. 接口总览

| 用途 | 方法 | 路径 |
| --- | --- | --- |
| 模型列表 | GET | `/v1/models` |
| 余额查询 | GET | `/v1/balance` |
| 图片生成 | POST | `/v1/images/generations` |
| 图片编辑 | POST | `/v1/images/edits` |
| Chat Completions 兼容生图 | POST | `/v1/chat/completions` |

## 3. 模型列表

`GET /v1/models` 无额外请求参数，只需要鉴权头。

返回字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `object` | string | 固定为 `list` |
| `data[].id` | string | 图片接口使用的模型 ID |
| `data[].created` | integer | Unix 秒级创建时间 |
| `data[].owned_by` | string | 模型提供方 |
| `data[].enabled_size_tiers` | string[] | 已开放的 `1k`、`2k`、`4k` |
| `meta.total_count` | integer | 启用记录总数 |
| `meta.unique_count` | integer | 去重后的模型数 |

2026-07-26 的历史实测返回 3 条记录，唯一模型 ID 为 `gpt-image-2`，只开放 `1k`。2026-09-12 通过同一中转的 `GET /v1/models` 再次实测 HTTP 200，当前返回 `gpt-image-2`、`gpt-image-2.5` 和 `gpt-image-2(Sub)`，三者均开放 `1k`。2026-09-29 通过当前默认端点再次实测，新增 `gpt-image-2.5-flare` 与 `gpt-image-2.5-sunburst`；sunburst 当前仍只开放 `1k`，因此 4K 尚未成为该模型的可用能力。脱敏回执见 `运行日志/模型列表_20260912.json` 和 `运行日志/模型列表_20260929.json`。

## 4. 图片生成

`POST /v1/images/generations` 使用文本 Prompt 生成图片，成功响应为 OpenAI Images API 风格的站内 URL。

请求字段：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `model` | string | 是 | 必须使用模型列表返回的 `data[].id` |
| `prompt` | string | 是 | 图片生成提示词 |
| `n` | integer | 否 | 1-10，默认 1 |
| `size` | string | 否 | 像素尺寸，例如 `1024x1024`；填写后优先 |
| `size_tier` | string | 否 | `1k`、`2k`、`4k`，默认 `1k` |
| `quality` | string | 否 | 以用户当前工作台文档为准：`standard` 或 `hd`；旧版页面曾把它写成 `size_tier` 兼容别名，不能与编辑端的 `high` 混用 |
| `resolution` | string | 否 | `size_tier` 的兼容别名 |
| `aspect_ratio` | string | 否 | `1:1`、`16:9`、`9:16`、`4:3`、`3:4`、`3:2`、`2:3` |
| `ratio` | string | 否 | `aspect_ratio` 的兼容别名 |
| `output_format` | string | 否 | `jpeg`、`png`、`webp`，默认 `jpeg` |
| `background` | string | 否 | `transparent` 表示透明背景，并自动使用 PNG |
| `referenceImages` | string[] | 否 | 用户提供的生成接口文档未声明该参考图字段或数量上限；本项目只把旧 JSON/data URI 路线的单图事实用于兼容记录 |
| `response_format` | string | 否 | 当前使用 `url`，返回站内图片地址 |

> **旧路线边界（2026-08-16）**：v001/v002 使用的是 `generations + application/json + referenceImages data URI`，两张和四张均返回 HTTP 500 `图片 base64 数据不正确`。这只证明旧传输合同失败，不能外推到编辑端点；生成接口文档本身没有给出“最多 4 张”的声明。

生成端点的兼容记录：

| 字段 | 当前值 | 含义 |
| --- | ---: | --- |
| 文档声明上限 | 未声明 | 生成接口文档没有给出参考图数量上限 |
| 请求层实测接受上限 | 1 | 单张 data URI 有重复成功；2、4 张探针失败，安全上限暂取 1 |
| 正式稳定生产上限 | 1 | 直连客户端硬门禁，正式任务不得突破 |
| 多参考探针 | 2 次 / 0 次成功 | v001=4 张、v002=2 张，各仅调用一次 |
| 生产采用 | `single-reference-only` | 多来源先构建一张输入参考板，再作为唯一 Image 1 上传 |

**原尺寸 multipart 猜测（2026-08-17）**：本项目又按用户要求尝试了
`POST /images/generations` + `multipart/form-data` + 重复 `images` 文件字段，发送 v034
manifest 的 12 张原始来源（总 17,217,596 字节）。服务返回 HTTP 400
`invalid_request / 请求参数不正确`，没有 URL 或模型原图。生成文档没有声明该字段，因而这次
只记为“猜测合同被拒绝”，不能改写成生成端文档上限，也不能把它与旧 data URI 的 Base64
失败合并成一个统一上限。

## 5. 图片编辑

`POST /v1/images/edits` 使用 `multipart/form-data`。`image` 或重复的 `images` 文件字段最多 10 张，单张最大 20 MB；也可按文档使用 JSON `image_url` / `data URI`，本项目本轮先验证文件上传路线。

当前工作台文档还为编辑请求提供 `quality=auto|low|medium|high`（以及 `size_tier`、`resolution` 兼容别名）。本项目把它作为 TaskSpec.production.quality 单独传给 `/images/edits`；它与内部审核档位 `quality_bar` 完全不同。生成端若设置质量，则使用生成文档的 `standard|hd` 值。

编辑任务默认只接受 AI同意/用户同意或已登记输入参考板。若用户明确要求修正一张最近的拒绝图，TaskSpec 可在 `edit-target` 上显式设置 `allow_rejected_edit_target=true`；这只允许把该图当“待修正目标”，不会把它登记成身份正例或合格参考。

本项目已按以下合同实测：`model`、`prompt`、`n=1`、`size=1024x1024`、`response_format=url`，重复 `images=@file`，不发送 Base64，也不手写 `Content-Type`（由 HTTP 客户端生成 boundary）。

| 档位 | 请求结果 | 原图 | 像素观察 |
| ---: | --- | --- | --- |
| 2 张 | HTTP 200、URL、PNG | 已下载 | Q 版作为书包翻盖印花出现；额外星形挂件，审核 blocked |
| 4 张 | HTTP 200、URL、PNG | 已下载 | Q 版印花、书包、双鱼佩、灰猫均出现；额外装饰，审核 blocked |
| 10 张 | HTTP 200、URL、PNG | 已下载 | 2×5 顺序中十个输入均可辨，审核 passed |

因此编辑端点的**文档上限和本次请求层观察上限均为 10**；稳定生产上限仍未知，因为每个档位只有一次请求，且 2/4 张存在额外物件。完整记录见 `正确接口_multipart复测记录_20260817.md`。

2026-08-17 又发送了 10 张原始分辨率独立文件：总字节数 16,324,008 的一轮返回 HTTP 400；
将两张最大来源移除、总字节数降为 9,904,541 后，仍是 10 张、仍为重复 `images` 文件字段，
返回 HTTP 200 和 1254×1254 PNG。这个差异提示可能存在整个 multipart 请求体量或上游路由阈值，
但两轮同时改变了来源和 Prompt，**不能当作精确总字节数上限**。原尺寸成功图的像素审核因左手
动作镜像而 blocked，所以请求接受不等于视觉合适或稳定一致性。

成功响应：

```json
{
  "created": 1710000000,
  "data": [
    {
      "url": "https://example.invalid/image.png"
    }
  ]
}
```

最小生成请求：

```json
{
  "model": "gpt-image-2.5-sunburst",
  "prompt": "产品摄影，白色背景，柔和棚拍光线",
  "n": 1,
  "size": "1024x1024",
  "response_format": "url"
}
```

## 6. 聊天兼容生图

`POST /v1/chat/completions` 用于兼容默认通过 Chat Completions 测试图片模型的程序；实际任务仍按生图接口计费。服务提取最后一条 `user` 消息作为真实生图 Prompt。

核心请求字段：`model`、`messages`，可选 `stream`、`n`、`size`、`quality`、`output_format`。

非流式成功响应的图片地址位于 `choices[0].message.content`，格式为 Markdown 图片：

```text
![image](https://example.invalid/image.png)
```

## 7. HTTP 错误

| 状态 | 含义 | 处理 |
| --- | --- | --- |
| 400 | 请求参数不正确 | 检查 `model`、`prompt`、`n` 与图片字段 |
| 401 | API Key 缺失或失效 | 检查鉴权头和 Key 状态 |
| 402 | 余额或订阅额度不足 | 检查余额或套餐 |
| 404 | 模型不存在或停用 | 重新请求模型列表 |
| 500 / 502 / 503 / 504 | 上游失败或超时 | 没有本地原图时按项目默认策略有界重试 |

错误结构：

```json
{
  "error": {
    "message": "错误说明",
    "type": "invalid_request_error",
    "param": null,
    "code": null
  }
}
```

兼容层必须把 `error.message`、`error.type`、`error.code` 和 `error.param` 分别写入脱敏请求审计；`safe_error_detail` 只能作为人类可读摘要，不能替代结构化字段。若连接、TLS 或超时导致没有 HTTP 响应，也必须写一条 `http_response_received=false` 的审计事件，记录异常类型、脱敏摘要和重试决定。若服务返回 `x-request-id` 等请求标识，记录该标识以便和服务端日志对照；不得落盘原始 Prompt、Key、Base64 或完整错误正文。

## 8. 当前工具兼容性

* Codex imagegen Skill 官方 `image_gen.py` 当前按 `data[].b64_json` 写文件；本服务当前只返回 `data[].url`，不能只改 Base URL 就假设官方 CLI 会成功落盘。
* 项目兼容层需要解析结构化 JSON、验证返回 URL 为 HTTPS、无鉴权下载图片、验证真实文件格式后再原样保存；不得把网页、错误 JSON 或本地排版结果称为模型成图。
* 不修改官方 `image_gen.py`。只有新服务真实生成并下载图片成功后，才更新项目本地 `生图.env`，并为项目包装器增加经测试的 URL 响应适配。

## 9. 实测记录

* **2026-08-16 旧探针 v001/v002**：四张、两张独立 256×256 PNG data URI 发送到 `/images/generations`，均 HTTP 500 `图片 base64 数据不正确`，没有 URL 或模型原图。它们保留为旧传输路线事实，不再作为编辑接口上限证据。
* **2026-08-17 编辑探针 v003/v004/v005**：按 `/images/edits` multipart 重复 `images` 文件字段分别发送 2、4、10 张；三次均 HTTP 200、返回 URL 并下载 1254×1254 PNG，且审计明确 `base64_used=false`。v003/v004 的 Q 版图分别作为书包翻盖印花出现，v005 十张均在 2×5 顺序中可辨。
* **2026-08-17 原尺寸探针 v006/v007/v008**：v006 的生成端 multipart 猜测（12 张、17,217,596 字节）HTTP 400；v007 的 edits multipart（10 张、16,324,008 字节）HTTP 400；v008 的 edits multipart（10 张、9,904,541 字节）HTTP 200 并取得 PNG 原图。v008 中 Q 版印花、书包、双鱼佩、灰猫和鱼干均可读出，但左手指向关系镜像，像素审核 blocked。完整报告见 `原尺寸多参考图连贯成图复测记录_20260817.md`。
* **能力结论边界**：编辑请求层至少接受 10 张，但每个档位只测一次，2/4 张还出现额外装饰；因此稳定生产上限和跨场景一致性仍未建立。所有模型原图已先用 `view_image` 查看并逐项复核，不能用 Prompt 或“参考图存在”替代像素证据。

* **v008**：模型列表成功；使用完整 v007 Prompt、`model=gpt-image-2`、`n=1`、`size=1024x1024`、`output_format=png`、`response_format=url` 调用一次，约 62.7 秒后返回通用 HTTP 400，无图片。服务没有给出具体错误字段。
* **v009**：保持模型、尺寸、输出格式和 URL 响应不变，只把 Prompt 缩短为 170 个字符。请求约 14.3 秒后仍返回 `HTTP 400 / invalid_request_error / 请求参数不正确`，`param` 为空，没有图片 URL 或文件。由此排除“v008 超长 Prompt 是唯一原因”；当前更可能是生成端点实现、账户路由或某个文档字段的兼容问题，但服务没有给出足够证据定位。未继续自动尝试删除字段或切换 Chat Completions。
* **v010**：严格照用户给出的 Python `requests` 示例，只发送 `model`、`prompt`、`n`、`size`、`response_format` 五个字段，不发送 v008/v009 中额外增加的 `output_format`。`POST /v1/images/generations` 返回 HTTP 200，随后不携带 Bearer Key 下载 `data[0].url` 也返回 HTTP 200；响应为 `image/jpeg`，JPEG 签名 `ffd8ff`，真实文件已保存。v009 与 v010 使用同一 Prompt，受控差异是删除示例外字段，因此前两次 400 不能归咎于 Prompt 或服务不可用。
* **PROP-WY-BAG-001 v007 根因复核**：旧客户端只保留 HTTP 状态码，遗漏了后台真实错误“图片 base64 数据不正确”，因此同一两图请求被误重试六次。生成端点仍保留单参考 data URI 兼容路线；编辑端点已改为独立 multipart 文件流，避免把两条合同混用。
* **响应证据审计规则**：收到 HTTP 500 说明响应对象和状态码已经返回，不等于“没有返回”。旧 v007 客户端在读到状态码后没有读取或保存正文，所以历史上只能确认“后台记录了 Base64 错误、客户端收到 500 并忽略正文检查”，不能反向声称六次 HTTP 正文必然包含同一句话。今后必须分别记录状态码、正文是否存在及字节数、`error.type`、`error.code`、`error.param`、安全摘要、请求 ID（若有）和后台证据来源；后台控制台错误不能冒充客户端 HTTP 正文。非 200 审计写入独立 `*_请求审计.jsonl`，不落盘原始正文、Prompt、Key 或 Base64。没有 HTTP 响应的传输异常也必须写入同一审计文件。
* **本地配置**：v010 真实交付成功后，已按用户决定把已忽略的 `生图.env` 中 `OPENAI_BASE_URL` 和 `OPENAI_API_KEY` 更新为该服务；示例文件只更新 Base URL，不保存真实 Key。官方 `image_gen.py` 未修改。

## 10. 工作区授权策略与凭证记录

* **策略文件**：`/home/tcbl/oc/.codex/config.toml`。
* **授权 API 端点**：用户于 2026-09-17 根据开发者控制台通知，把当前默认端点切换为 `https://aipais.de/v1`。旧域名 `https://ai.yccc.me/v1` 只保留在历史请求审计中；`https://new-api.abrdns.com/v1` 仍是已授权历史备用站点，不得自动切换。
* **允许的鉴权请求**：当前默认 API 主机允许模型查询、图片生成和图片编辑；本项目当前默认模型为 `gpt-image-2.5-sunburst`，该模型当前仅开放 `1k`；`gpt-image-2.5` 和 `gpt-image-2` 保留为中转可见的历史/备用模型。Key、当前生产 Prompt 和经过预检批准的参考图只能发送到当前选择的 API 主机。
* **图片下载**：生图 API 端点与结果下载主机分离。历史响应曾返回 `free-api.yccc.me/images/...`，也曾返回 `disk.aipais.de`；这些都只是下载主机，不是第二个生图 API。客户端对响应返回的精确 URL 执行 GET，允许 Provider 使用任意 HTTPS 主机和路径；任务 JSON 的 `download_host` 仅保留为历史观察字段，不再作为下载白名单。协议、端口、凭据、fragment、重定向、Content-Type、大小、文件签名和完整解码校验仍然有效。
* **下载鉴权边界**：实测图片 URL 无鉴权即可下载，因此不向下载地址发送 Key、Prompt、参考图或 Authorization。把凭证额外发送给静态下载地址没有接口用途，只会扩大凭证和素材暴露范围。
* **当前明文凭证位置（2026-12-01）**：所有生图工具共用仓库根目录已忽略的 `.env.private/.env.local`。`OPENAI_*` 只属于官网，`AI_PAI_*` 属于 AI-PAI，`BOFT_*` 属于 BOFT，其余渠道各用独立变量。明文 Key 不复制到策略、Prompt、审核、日志或接口文档；缺少配置时不回退到内置 Key。
* **历史授权 Key 指纹（不用于当前轮换凭据）**：AI-PAI 当时为 SHA-256 `39d258dfec0092ccd0917211684a2d1fa357239c81ff498db81a8f6405e6fdd0`；`new-api.abrdns.com` 为 SHA-256 `d6f161fe159adb74cf4a9796fde47be959a2359d5983d11d1630055aad12a92c`。当前工作流与探针协议编译器从统一 env 计算新任务指纹；旧任务与回执不追改，重新执行前需用当前配置重新准备，禁止交叉发送 Key。
* **历史验证**：当时 `.codex/config.toml` 通过 Python `tomllib` 解析，两组本地 Base URL 与 Key 指纹与当时策略一致。该记录不作为 2026-12-01 轮换后凭据的联网验证。

## 11. 项目默认重试

* 默认重试脚本允许 3–5 次有界尝试（每次尝试都占同一共享账本的一个请求号），相邻尝试等待 5–15 秒；429 遵守 `Retry-After`。单个 TaskSpec 的基础上限仍为 3，超过它必须通过同一 `budget_id` 的显式 `budget_extension` 扩展。
* 只重试无本地原图的网络超时、连接中断、408、429 和真正的临时 5xx。即使外层状态是 5xx，只要响应正文已经明确为 Base64、图片数据、参数或 `invalid_request_error`，也必须立即停止。400、401、402、403、404、参数错误、鉴权错误、余额不足、模型不存在和内容安全拒绝立即停止。
* 已取得图片 URL 时优先恢复同一 URL 下载，不重复生成；本地原图存在后不再做传输重试。
* 每次 attempt 必须写入对应预检与运行日志。达到当前账本上限或重试上限后恢复 `DESIGN/NO`，不切换站点、不无限重试；无 HTTP 响应的未知结果必须先核对账本后再继续。

## 12. Provider 适配边界

* 当前直连适配器登记为 `ai-pai-build-42`：生成路线为同步 JSON、`data[0].url`、单参考兼容；编辑路线为同步 multipart、重复 `images` 文件字段、文档/观察上限 10 张，稳定生产状态仍为实验性。
* 生成和编辑是两个独立的请求合同。不能把生成端点的 `referenceImages` data URI 字段改名或复用到编辑端点，也不能因为生成路线的 Base64 失败而拒绝编辑路线的 2–10 张文件。
* `client_request_id` 只作为本地请求审计的稳定关联 ID；当前服务没有经过项目实测或文档确认的幂等键能力，因此不会擅自发送 `Idempotency-Key`。
* 其他服务必须先登记独立 Provider 能力档案和响应契约，不能只替换 Base URL 就复用当前适配器。
