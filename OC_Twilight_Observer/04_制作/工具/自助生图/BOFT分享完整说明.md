# BOFT Sunburst 生图：分享完整说明

这份文档可以单独转发给需要使用本项目 BOFT 生图工具的人。它包含接口用法、项目工具、代理配置、参考图规则，以及本次实际调用中验证过的限制和解决办法。

文档不包含 API Key。Key 只能放在本机被 Git 忽略的 `.env.private/.env.local` 中。

## 先记住三条

1. BOFT 是按次计费的图像渠道。只有明确确认要用 BOFT 生图时才调用；不要因为提示词小改就自动重试，也不要在网络结果未知时盲目重发。
2. `resolution=4K` 不是保证输出就是 4K。必须检查返回图片的真实宽高。当前 Sunburst 的 `/images/edits` 对比例尺寸出现过回退到 `2880×2880` 的情况。
3. 要求服务端严格输出指定尺寸时，优先使用显式像素尺寸，例如 `size=3840x2160`。本次实测该方式成功返回了准确的 `3840×2160`。

## 本项目使用的通道

```text
API 地址： https://api.boft.ai/v1
直连地址： https://api-direct.boft.ai/v1
模型：     gpt-image-2.5-sunburst
代理：     http://host.docker.internal:7897（WSL 访问 Windows 主机）
质量：     high
```

`api.boft.ai` 和 `api-direct.boft.ai` 都是允许的 BofT 地址。长耗时媒体任务官方更推荐 `api-direct.boft.ai`，但本次按用户指定使用了公共入口 `api.boft.ai`。

BOFT 工具不是项目默认供应商。项目默认的 AI-PAI 路线仍由其他工具管理；要走 BOFT，必须明确选择 BOFT 脚本。

## 文件位置

- API 说明：[BOFT图片API.md](./BOFT图片API.md)
- 生图程序：[BOFT直连生图.py](./BOFT直连生图.py)
- 使用说明：[使用说明.md](./使用说明.md)
- 配置模板：[生图.env.example](./生图.env.example)
- 默认值：[../视觉生产策略.py](../视觉生产策略.py)
- 单元测试：[测试/test_BOFT直连生图.py](./测试/test_BOFT直连生图.py)

实际凭据文件是仓库根目录的 `.env.private/.env.local`，已经被 `.gitignore` 忽略，不应分享或提交。

Linux/WSL 固定使用项目解释器：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python
```

## 配置

将 `生图.env.example` 的格式用于仓库根目录 `.env.private/.env.local`，只在这一份文件填写自己的 Key：

```dotenv
BOFT_API_KEY=在本机填写
BOFT_BASE_URL=https://api.boft.ai/v1
PROXY_URL=http://host.docker.internal:7897
```

如果代理程序运行在同一个 Linux 环境，才使用 `http://127.0.0.1:7897`。如果代理运行在 Windows 主机、而脚本运行在 WSL，`127.0.0.1` 指向 WSL 自己，通常会连接被拒绝；本次验证可用的是：

```dotenv
PROXY_URL=http://host.docker.internal:7897
```

工具会把该代理同时用于 HTTP 和 HTTPS，并设置 `trust_env=False`，避免系统环境变量中的其他代理偷偷改变请求路线。

## 最小运行示例

### 纯文字生成

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  '/home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/自助生图/BOFT直连生图.py' \
  --prompt '白色背景上的三视图角色设定图' \
  --size 3840x2160 \
  --quality high \
  --output '临时文件/boft/三视图.png' \
  --env '/home/tcbl/oc/.env.private/.env.local'
```

### 带参考图的编辑/生成

带 `--image` 时，工具使用 `POST /v1/images/edits`，每张参考图都会独立作为 multipart 的 `image` 字段上传：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  '/home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/自助生图/BOFT直连生图.py' \
  --prompt '严格参照参考图生成横向三视图，保持人物身份和发型结构' \
  --image '/项目内/人物参考.png' \
  --image '/项目内/发型辅助参考.png' \
  --size 3840x2160 \
  --quality high \
  --resolution 4K \
  --channel boft-4k \
  --output '临时文件/boft/角色三视图.png' \
  --env '/home/tcbl/oc/.env.private/.env.local'
```

`--resolution 4K` 在这里主要用于渠道标记和参数校验；当 `--size` 是显式像素格式时，工具会按文档移除 `resolution` 字段，真正控制尺寸的是 `size=3840x2160`。

正式联网前先做 dry-run：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  '/home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/自助生图/BOFT直连生图.py' \
  --prompt '测试构图' \
  --size 3840x2160 \
  --quality high \
  --resolution 4K \
  --channel boft-4k \
  --dry-run
```

dry-run 不读取 Key、不联网、不写图片；它只检查最终会发送的脱敏 payload。

## 尺寸参数怎么理解

BOFT 文档提供两种尺寸写法，另有 `auto`：

| 写法 | 示例 | `resolution` 是否生效 | 适用情况 |
| --- | --- | --- | --- |
| 自动 | `size=auto` | 否 | 不在意最终尺寸 |
| 比例 + 分辨率 | `size=16:9`、`resolution=4K` | 是（按文档） | 服务端确实遵守比例时 |
| 固定像素 | `size=3840x2160` | 否 | 必须锁定实际像素时 |

按文档，常见目标尺寸包括：

```text
16:9 + 1K = 1360×768
16:9 + 2K = 2736×1536
16:9 + 4K = 3840×2160
3:2  + 4K = 3520×2352
1:1  + 4K = 2880×2880
```

## 本次实际踩过的尺寸坑

第一次 S008 P3-P4 请求发送了：

```text
size=3:2
resolution=4K
quality=high
```

请求本身没有错，但 Sunburst 的 `/images/edits` 返回了 `2880×2880` 方图，画面上下出现白边。第二次三视图请求发送了：

```text
size=16:9
resolution=4K
quality=high
```

同样返回了 `2880×2880`。这说明当前 Sunburst 编辑接口可能忽略比例尺寸和 `resolution` 的组合，把结果回退到 4K 方图。

之后改用：

```text
size=3840x2160
quality=high
```

工具自动去掉 `resolution` 字段，服务端最终返回了准确的 `3840×2160`。因此，当前要固定宽屏三视图，优先使用显式像素写法，并在落盘后用 Pillow 或工具返回的元数据核对真实宽高。

不要只根据文件名里的“4K”判断成功；实际尺寸不对时，应该记录为参数未兑现。

## 请求头和 multipart 结构

带参考图的请求是：

```http
POST https://api.boft.ai/v1/images/edits
Authorization: Bearer <本机 Key>
Content-Type: multipart/form-data; boundary=<requests 自动生成>
```

`Content-Type` 不要手写 boundary。Python `requests` 会自动生成 boundary、`Content-Length` 和 multipart 编码。

表单字段示例：

```text
model           = gpt-image-2.5-sunburst
prompt          = 提示词文本
size            = 3840x2160
quality         = high
n               = 1
response_format = url
output_format   = png
image           = 人物参考图
image           = 辅助参考图
```

当 `size` 是比例格式时还会发送 `resolution=1K|2K|4K`；当 `size` 是显式像素格式时，工具会移除该字段。

没有 `--image` 时，工具改用 JSON 的 `POST /v1/images/generations`。返回 URL 后，工具用不带鉴权的 HTTPS GET 下载，并检查 Content-Type、文件签名、完整解码和尺寸。

## 参考图的正确分工

参考图越多，模型越可能把脸、服装、发型和背景混在一起。每张图必须写清楚“管什么”和“不继承什么”：

```text
人物主参考：只管身份、脸、服装、比例和主发型。
发型辅助参考：只管马尾连接、厚度、连续轮廓和发梢方向。
场景参考：只管场景环境观感，不管人物。
```

用户明确指出有问题的图不要上传，即使它看起来能补充细节。尤其是带水印、带错误发型、带错误构图的图，模型可能把水印、错误发尾或旧画面一起继承。

本次未央三视图任务中，Image #3 被用户指出发尾有问题并带右下角水印，所以它没有上传、没有复制、没有保存。Image #1 位于项目外部 `/mnt/d/TEMP`，工具要求参考图位于项目目录内，因此只复制了一份到项目临时目录作为上传副本；这不是模型生成，也没有改动原图。

## 发型提示词的经验

只说“自然波浪”容易得到碎玻璃、细碎分叉、外翻钩尾或蛇形小卷。更稳定的写法是同时写正向结构和硬性排除：

```text
发束厚实、连续、平滑、有重量感；波浪数量少、弯曲半径大；发梢圆钝、向下收束、略微向内弯。
禁止尖刺、飞丝、碎发团、碎玻璃质感、晶体状高光、片状断裂、细小分叉、外翻钩尾、发梢爆开和风吹散乱。
```

参考图已经把发型表达得很好时，不要在提示词里重新设计一套相互冲突的发型；应明确“严格参照参考图，不要过度修饰”，只补充硬性禁止项。

## 计费和重试规则

本次会话把 BOFT 当作约 8 分钱一张的 4K 渠道处理。正式调用前要完成：

1. 确认模型、尺寸、质量和参考图列表。
2. 运行 dry-run，确认 endpoint、字段和参考图顺序。
3. 只发出一次正式请求。
4. 返回 URL 后先恢复下载，不重复生成。
5. 检查本地图片的真实尺寸和内容，再决定是否向用户展示。

网络超时、连接中断或进程中断时，远端结果可能已经生成。先核对服务端和本地证据，不能因为没有立即看到文件就直接重发。参数错误、鉴权错误、余额错误、模型不支持或安全拒绝也不应自动重试。

工具不会自动切换到另一个模型，也不会为了“试试看”自动再扣一次 BOFT 费用。

## 已验证的实例

### S008 P3-P4 方案 A

- 请求：`size=3:2`、`resolution=4K`、`quality=high`
- 参考图：未央人物主图 + P3 卧室场景图
- 实际返回：`2880×2880`
- 结论：比例参数在 Sunburst 编辑接口上没有兑现
- 回执：[S008 方案 A 回执]（历史路径 `../../../临时文件/02_故事/S008_响指门就开/BOFT_S008_P3-P4_方案A_20261001/S008_响指门就开_P3-P4_方案A_v001_receipt.json`；仅溯源，当前不可用）

### 未央三视图固定像素

- 请求：`size=3840x2160`、`quality=high`
- 参考图：用户提供的 Image #1 + Image #2
- Image #3：未上传，因发尾问题和水印被排除
- 实际返回：准确的 `3840×2160`
- 结论：显式像素控制在 Sunburst 编辑接口上有效
- 回执：[三视图回执]（历史路径 `../../../临时文件/角色资产/BOFT_未央三视图像素4K_20261001/BOFT_未央三视图像素4K_v001_receipt.json`；仅溯源，当前不可用）

## 交付和安全检查

- 输出路径必须位于项目目录内。
- 每次生成都要保存提示词、模型原图和脱敏回执。
- 回执记录模型、地址、代理、参数、参考图职责、实际尺寸和 SHA-256，但不记录 Key。
- 参考图原图、模型原图、诊断裁切和最终交付图要分别标明用途。
- 不要把 `.env.private/.env.local`、API Key、临时 URL 或带鉴权的请求复制给朋友。
- 分享给朋友时，分享本文件、`BOFT图片API.md`、`BOFT直连生图.py` 和 `生图.env.example` 即可。

## 官方资料入口

- BOFT 机器可读索引：<https://api.boft.ai/llms.txt>
- BOFT 完整机器可读资料：<https://boft.ai/llms-full.txt>
- BOFT OpenAPI：<https://boft.ai/openapi.json>
- BOFT 模型查询：<https://api.boft.ai/v1/models>

文档页面写的是供应商通用能力；最终是否兑现尺寸、模型和编辑字段，要以当前模型的实际响应为准。
