# Dot 独立制作与私库 Git 执行

2026-12-02 用户确认：每天仅由 DS 生成故事和任务；分镜、生图、审核、返修和发布均由 Dot 完成，不再等待 Codex 接力。仓库保持私有。原每小时任务继续使用，下一次唤醒从 [任务清单](Dot生图任务清单.md) 和本卡恢复。

## 分工和接续

- 每天北京时间 09:00，原 `weiyang-daily-stories` 只调用 DS 产出十篇故事及制作任务，按日期只补缺口。日任务提交正文、DS 原始回执及 `每日故事任务/YYYY-MM-DD.json`；不等待前批 final，不拆视觉分镜、不审核图片。原 `weiyang-daily-review` 保持暂停。
- Dot 原每小时任务自动唤醒，同次任务内连续推进审核、分析、返修和描述迭代；没有新供稿时也接续当前批，不等待每日09:00或Codex催办。仍遵守既有累计额度、返修上限和次日迭代规则。
- Dot 先恢复当前活动批和真实在途，再读取每日故事任务。新故事依日期排队，接纳时登记原 `daily_cycles`、`stories` 和所需图片；不覆盖旧批、不重置任何已有 image_id 的额度。Dot 负责详细分镜、参考、提示词、内置 imagegen、独立读者、返修、次日描述迭代和正式发布。需要改 DS 原文时，写回同一每日任务的文字修订请求，由下次每日 DS 任务优先处理；其他可行工作继续。
- 每个现行展示方案最多五次实际返修，同版至少三次独立完整通过；每 image_id 累计 20 次，旧请求、失败和在途均计入。`reader-impact-v1` 继续适用。当天用尽返修次数不换名重开，次日由 Dot 据真实失败修订表达。
- Dot 新的描述迭代填写 `iterated_by: "dot"`、`workflow_policy: "dot-independent-v1"`。后续独立复核沿用历史字段名 `main_review`，填写 `reviewer: "dot"`、同一 workflow_policy、`reviewer_role: "independent_reviewer"`、真实 `actual_reader`、新 `context_id`/创建和实读凭据、`opened_at`/`reviewed_at`。读者须未参与本图本批审修，复核时间晚于该批最后审修，覆盖当前版和最新轮次。不得将 Dot 自己的粗看冒充独立复核；旧 main 记录原样保留。
- 基础页通过正式检查可作为在制页提交。整篇发布仍须齐页并通过原 `final`，然后同步 `精选作品/`、逐篇收录记录、`curated-images.json`、`精选画廊.md` 和 README。按已有 ID 分配规则防重，核对远端实际文件。内置 imagegen 无法交付真实 4K 时标记该阶段待续，不以放大图冒充重绘，不自动切换付费 API。

## 原件和 Git 检查

原件继续按 [兼容读取](素材读取桥接/使用说明.md) 从固定生产提交自动还原。GitHub Actions 在同一私库内取得真实 Git 历史，并执行原 `漫画生产清单.py`。Dot 通过已有 GitHub 连接器写小请求，Actions 自动响应；无需本机/Codex 在线，不向 Dot 传 GitHub token。远程检查回执只证明脚本结果，视觉判断仍由真实独立读者完成。

请求目录为 `OC_Twilight_Observer/04_制作/Dot执行请求/`。每次使用唯一 job_id（字母数字开头，只含字母数字、`-`、`_`，最多 80 字符），提交 `<job_id>.json`。请求一经提交不覆盖，失败后有新证据再用新 ID。示例里的提交须替换为实际 40 位 SHA：

```json
{
  "schema_version": 1,
  "job_id": "P10-attempt08-preflight-20261202-01",
  "operation": "gate",
  "base_commit": "本次固定的真实生产提交SHA",
  "checks": [
    {"gate":"batch","step":"repair","work_order":"READER-20261201-SEVEN","image":"DS20261126-08-P10"},
    {"gate":"prompt-plan","image":"DS20261126-08-P10","request":"OC_Twilight_Observer/04_制作/日志/20261201_十篇通读返修/READER-20261201-SEVEN-R01/DS20261126-08-P10/P10第08次拟发请求_未发送.json"}
  ]
}
```

将请求及其新输入文件提交到 `codex/curated`，就会触发 `.github/workflows/dot-git-worker.yml`。从 `codex/dot-runtime` 的 `jobs/<job_id>.json` 取得真实结果，核对 job_id、job_blob、requested_base、checked_commit、每道实际退出码和 status。尚无回执只表示待执行，不能记通过，也不能为等回执生成新图。可同次任务间隔约 30 秒读取，等待期间处理其他不依赖该门禁的工作；跨小时仍读原 job，不重复提交。

普通单页门禁的回执绑定 `checked_commit`。发图前再核该提交、实际账本与本机在途。生产头已变时以新头重检；批量预检另有下面的逐页复核入口。正式门禁支持 `structure`、`batch`、`prompts`、`prompt-plan`、`dot-review`、`4k`、`staged` 和 `final`。`staged` 的基线取本次文件改动之前的提交。

### 同一次唤醒的工作队列与批量预检

1. 有完整 Git 工作树时，执行 `python3 OC_Twilight_Observer/04_制作/工具/Dot本轮待办.py --work-order <工单> --round-id <最新冻结轮>`。本机有未上传的真实调用时，传 `--local-facts <账本.jsonl>` 合并核对。云端仅有 GitHub 连接器时，向上述请求目录一次提交以下 JSON。将占位的 job_id、base_commit 换成本次唯一 ID 与实际 40 位生产提交。

   ```json
   {"schema_version":1,"job_id":"<唯一ID>","operation":"work_queue","base_commit":"<完整生产提交>","work_order":"READER-20261201-SEVEN","round_id":"READER-20261201-SEVEN-R01","checks":[]}
   ```

2. 从 `codex/dot-runtime:jobs/<job_id>.json` 读取 `checks[0].result.pages`。 已封账时先读 `suggested_members` 与 `suggested_blocked`，以真实队列准备后继整轮。上轮有凭据暂缓且尚无处置的图，从同一冻结图和未完单图号继续；旧正式实读及其时序仍保留，已有实读的页续具体处置，未读页才分派新独立上下文。版本冲突或新证据尚不足的页按原工单登记真实阻塞与恢复条件。已停用后采用次日真实描述的新方案，从新单图批第一轮和原累计额度开始。对全部 `formal_rereview` 分派独立读图；`reuse_formal_rereview` 沿用原实读与裁决；`blocked` 保留其特定恢复条件。归档新读图证据并合并本轮真实增量；已有合规 fail 照实进入后续处置。对在途或有调用未记入清单的页，先找回该调用。队列只提供待办。
3. 轮到可返修的页时，将同一轮中已就绪的多份拟发请求一起提交为 `operation: "batch_preflight"`；沿用上述公共字段，增加 `pages: [{"image":"<页ID>","request":"<本页已提交的拟发JSON路径>"}, ...]`。整轮检查只取一次共享结果，各页再核实际轮次、预算、在途、输入及正式 prompt-plan。逐页读取回执 `pages[].status`。批级 `partial` 时继续其中明确 `passed` 的页，未通过页看各自原因。拟发稿标明实际依赖；跨页依赖的后页须等前页输入就绪，再用新头预检。等待时先处理独立页。
4. 正式预检回执从结果分支按 job ID、请求 blob 与固定提交取回。逐页实际调用前，运行 `python3 OC_Twilight_Observer/04_制作/工具/Dot复核批量预检.py --receipt <回执.json> --image <页ID> --head <当前生产头>`。核对该页返回的 `request_blob`、`prompt_sha256` 与有序参考原件。生产头在检查期间变化时，回执的 `recheck_required` 提醒复核。即使复核通过，还须核本机和远端实际在途与剩余次数；只对即将发出的那一页登记真实 started，绝不批量预写启动或重派有在途的调用。
5. 若生产头前移，逐提交将 GitHub 的完整 `compare/父SHA...子SHA` 结果依次作为 `--compare <原始JSON>`，以 `--ledger-root <目录>` 提供按仓库原路径还原的完整新账本。只对工具确认证据完整、变化局限于同批其他页的工作记录时沿用已通过的单页预检，参考和拟发稿仍从原预检提交按 blob 取回。核不清、生产清单或依赖发生变更时，只把剩余就绪页合在新头重检一次。由同一个协调者依次登记同篇账本。若有多个写者，使用能以已读账本 blob 为条件的原子更新；连接器无法提供该条件时，先排除重复协调者。写入冲突时，恢复远端最新事实并对账。同一页的生图、即时审核及后续正式审核各自登记真实时间。 更新调用账本时从固定 Git blob 或读取镜像恢复完整字节。追加前逐行校验为 JSON 对象，追加后核对旧账本仍是逐字节前缀；连接器的显示预览可能包含截断提示。
6. 新的即时实读在原页 `dot_reviews` 追加 `review_phase: "immediate"`。全批修完后的真实独立实读追加 `review_phase: "batch_rereview"`，绑定同轮、修后版本和摘要，保留已归档的即时读图。独立实读回执和上下文各自唯一。跑整轮 `submit` 核对哪些页可交；合格图片走原发布入口，仍有硬伤的页续作。同一张终版连续三次通过的条件继续适用。

## 24 MB 清单自动回写

1. 固定生产提交，完整还原 `production_manifest`，保留一份未修改的基线文件。只把真实新调用、审核、处置、候选和任务进度合入副本；新证据先用原连接器提交到同一私库，避免清单引用尚未提交文件。
2. 使用仓库的 `工具/Dot准备清单回写.py` 生成请求和补丁。工具只在临时本地 Git 目录计算清单差异，无需云电脑 GitHub 认证：

```bash
python3 OC_Twilight_Observer/04_制作/工具/Dot准备清单回写.py \
  --base-commit <基线完整提交> --base-file <未改的完整清单> \
  --updated-file <合入真实事实后的完整清单> --job-id <唯一ID> \
  --output-root <云电脑工作目录>
```

3. 将输出的同名 JSON、patch 两个小文件放在同一次连接器提交中。不要把整个 24 MB 文件传给连接器，也不要把编码正文或补丁全文打印给模型。执行器校验原提交与原清单 blob、补丁和目标摘要，只允许改唯一清单，实际运行结构检查及请求中的阶段检查，然后刷新原件镜像、精确提交并正常快进推送。
4. 读取结果分支回执，`status=passed` 后再核对 production_commit 上的清单与镜像。若其他任务已改变基线，执行器报冲突并保留对方内容；Dot 取新基线按对象合入自己的真实增量，生成新请求，不重复生图、不覆盖旧记录。失败回执不代表清单已保存。
5. 清单事实保存不等于图片放行。轮末仍运行整轮 submit、逐图 dot-review；正式图片和画廊按下面的候选发布请求执行，不能先向正式目录提交图片再检查。新参考、工作原图和实际调用事实按原规则及时归档，不冒称精选。回写器强制保护旧预算、提示词基线、冻结工单/轮次及旧审核修复，允许补齐缺失字段和追加真实新事实。新封账或完成状态会自动要求相应正式门禁。候选回写不能用只读取旧远端的 `prompts` 作为候选通过证据。

## 正式图片与画廊的候选发布

Dot 先将模型原图以工作稿身份归档，将待发布的索引、画廊、README 和逐篇收录 JSON 存在 `Dot执行请求/候选/<job_id>/`，保持当前正式目录不变。创建 `operation: "publish"` 的小请求，声明 `stories` 与 `files`。每个 files 项为 `{ "source": "已归档源路径", "target": "正式目标路径", "source_blob": "源文件40位Git blob" }`；其他顶层字段仍是 schema_version、job_id、base_commit、checks。

正式图片目标须为该故事的 AI同意路径或精选作品路径，并直接登记在候选清单的同一 image_id 下。若需迁移路径，随本 job 附上同格式 manifest patch；仅改当前发布路径，保留已审核版本、SHA、稳定额度和全部审修记录，原工作原图保留。不能添加伪图记录来绕开身份核验。旧正式图片的不同字节不可覆盖，使用新版本路径。

执行器在隔离候选工作树核对每个源 blob、图的内容身份、候选清单以及所属故事，再对全部候选改动强制运行原 `staged`。纯 AI同意基础页按原逐图与整轮检查提交，可在 `checks` 声明单个 `staged` 工单范围，候选必须通过工单归属、整轮达标集合与实发归档检查；其他候选仍走全库 `staged`。基础页不要求后置4K先完成；一旦包含精选图、收录记录、索引、画廊或README，则对本单每个故事再强制运行 `final`。基础页和整篇精选分不同 job，避免把别篇尚未到4K的在制页混入精选单。所有检查通过，才将候选文件和清单与回执一起正常原子推送；失败不进入正式目录。发布支持的目标仅为本项目正式图、精选作品、逐篇收录记录、现有索引/画廊/README，不支持任意代码、配置或删除。Dot 核对回执的 candidate_tree/published_tree、production_commit 及远端文件后才报发布完成。不得将通过另一篇故事的 final 当作本篇发布凭据。

## 现行工单

每次从[Dot 生图任务清单](Dot生图任务清单.md)及最新生产清单恢复。当次依真实读图、调用和远端回执持续更新。每次跨页等待只暂停相互依赖的动作；同一生产清单的写入合并为一个补丁，保持已有事实和时间，收到生产提交后在新基线上继续。达到整批复审阶段后，同一次唤醒处理全部未完成的独立读图并尝试轮末检查。清单上某张图已经生成且有原件时，直接使用该版续审。
