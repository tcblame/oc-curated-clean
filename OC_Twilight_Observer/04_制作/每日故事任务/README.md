# 每日 DS 供稿队列

每个供稿批次沿用原北京时间日期的 `YYYY-MM-DD.json`。原每日 09:00 任务先核验活动批十篇均通过终版，再提交下一批的 DS 完整故事、制作任务及实际调用回执。提前生成的稿件和回执保留原身份，放行后沿原批补齐。Dot 原小时任务按批次顺序续作。

```json
{
  "schema_version": 1,
  "date": "YYYY-MM-DD",
  "cycle_id": "WEIYANG-YYYYMMDD",
  "expected_count": 10,
  "stories": [
    {
      "story_id": "DSYYYYMMDD-01",
      "title": "DS篇名",
      "story_path": "OC_Twilight_Observer/02_故事/当日目录/篇目/故事正文_DS原文.md",
      "task_path": "OC_Twilight_Observer/02_故事/当日目录/篇目/制作任务_DS原文.md",
      "source_receipt": "OC_Twilight_Observer/02_故事/当日目录/篇目/调用状态.json",
      "text_owner": "DS",
      "state": "ready_for_dot"
    }
  ],
  "missing_slots": [],
  "text_revision_requests": []
}
```

这是结构示例，不能复制为已完成事实。故事与任务正文来自 DS；仅 ID、路径和队列字段由日任务机械整理。未完成槽位写入 missing_slots，保留实际原因与原请求位置。同日只补缺口，不覆盖已交付原文、不将结果未知请求重发。

Dot 根据稳定 story_id 接纳一次，在唯一生产清单记录来源和接纳提交，保持已有活动批顺序。DS原文需要修改时，向对应队列的 text_revision_requests 追加具体问题、原文位置、原因及请求ID；日任务优先交DS修订，新旧原文及来源均保留，Dot验收到新稿后更新请求状态。不得用Codex或Dot改字后冒充DS。
