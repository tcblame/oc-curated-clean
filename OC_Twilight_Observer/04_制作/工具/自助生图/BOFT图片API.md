# BOFT GPT Image 2.5 Sunburst 直连渠道

本渠道是 AI-PAI 之外的显式备用路线，脚本为 `BOFT直连生图.py`。只有用户明确说“使用 BOFT”或指定 BOFT 的 2K/4K 生图时才调用；它不会改变现有 AI-PAI 默认任务，也不会把 BOFT Key 映射到 `OPENAI_API_KEY` 或 `AI_PAI_API_KEY`。脚本默认模型为用户指定的 `gpt-image-2.5-sunburst`。

## 认证与地址

凭据只放在仓库根目录、已被 Git 忽略的 `.env.private/.env.local`：

```dotenv
BOFT_API_KEY=在本机填写当前有效 Key
BOFT_BASE_URL=https://api-direct.boft.ai/v1
PROXY_URL=http://host.docker.internal:7897
```

`https://api.boft.ai/v1` 是同一 BofT API 的公共兼容入口。用户明确指定该地址时可以填写它；默认仍使用 `api-direct.boft.ai/v1`。两者都使用同一套请求字段和认证方式；模型是否接受 2K/4K 以服务端实际响应为准。

Key 可直接轮换，不需要改脚本。脚本不会把 Key 写入输出、请求摘要、日志或 Prompt；示例文件只保留空值。

脚本默认通过 `http://host.docker.internal:7897` 使用 Windows 主机代理，并把它同时用于 HTTP 和 HTTPS 请求；只有仓库根目录的 `.env.private/.env.local` 明确提供其他 `PROXY_URL` 时才替换默认值。脚本关闭系统环境代理的自动继承，避免请求路线漂移。

## 2K/4K 渠道

| 渠道标记 | 参数 | 说明 |
| --- | --- | --- |
| `boft-2k` | `--resolution 2K` | BOFT GPT Image 2 约 2K 分辨率档位 |
| `boft-4k` | `--resolution 4K` | 默认渠道；不写 `--resolution` 时使用 |

比例尺寸（如 `1:1`、`16:9`）与 `resolution` 一起传递。显式像素尺寸（如 `2048x2048`）按 BOFT 文档执行，`resolution` 在该写法下不生效；脚本仍会检查 16 倍数、像素预算和最长 3:1 比例。

## 运行

Linux/WSL 使用项目解释器，不使用裸 `python`：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  '/home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/自助生图/BOFT直连生图.py' \
  --prompt '海面上绚丽多彩的美丽日落' \
  --output '临时文件/boft/日落.png'
```

显式 2K：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  '/home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/自助生图/BOFT直连生图.py' \
  --resolution 2K --size 16:9 \
  --prompt '桌面宽屏构图' \
  --output '临时文件/boft/桌面.png'
```

正式联网前可先做脱敏 dry-run；该命令不读取 Key、不联网、不写图片：

```bash
/home/tcbl/oc/OC_Twilight_Observer/.venv/bin/python \
  '/home/tcbl/oc/OC_Twilight_Observer/04_制作/工具/自助生图/BOFT直连生图.py' \
  --prompt '测试构图' --dry-run
```

脚本默认使用同步 `POST /v1/images/generations`、`model=gpt-image-2.5-sunburst`、`resolution=4K`、`quality=high`、`response_format=url`，收到临时 URL 后立即通过不带鉴权的 HTTPS GET 下载并校验图片。传入 `--image` 时改用 `POST /v1/images/edits` 的 multipart `image` 字段。网络未知结果不会自动重试，需先核对 BOFT 侧结果。

成功时先输出脱敏 JSON 摘要，最后一行（多图时每行一个）是实际图片绝对路径。脚本只允许在 `OC_Twilight_Observer` 项目目录内写输出。

## 文档来源

- BOFT 机器可读索引：`https://api-direct.boft.ai/llms.txt`
- 本实现依据 BofT 的机器可读索引、GPT Image 文档及用户提供的请求/响应字段：`/v1/images/generations`、`/v1/images/edits`、`model=gpt-image-2.5-sunburst`、`resolution=2K|4K`、`quality=low|medium|high`。若该模型返回不支持某个分辨率，工具会原样报告接口错误，不自动切换模型或重复请求。
- 用户提供文档未声明 BOFT 的余额查询、异步任务或幂等键，本脚本不猜测这些能力，也不调用未声明的端点。
