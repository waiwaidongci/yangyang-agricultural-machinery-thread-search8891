# 旧式农具零件图的螺纹标记的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`check-thread-lead-residuals` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-thread-drawings` | `accepted`、`rejected` |
| 2 | `source-rejections` | `rejected` |
| 3 | `publish-thread-index` | `generation`、`applied` |
| 4 | `interpret-thread-specification` | `outcome`、`scope`、`generation` |
| 5 | `check-thread-lead-residuals` | `status`、`violations`、`generation` |
| 6 | `record-thread-interpretation` | `outcome` |
| 7 | `open-repair-case` | `created` |
| 8 | `resolve-repair-case` | HTTP 409 |
| 9 | `stage-thread-drawings` | `accepted`、`rejected` |
| 10 | `publish-thread-index` | `generation`、`applied` |
| 11 | `check-thread-lead-residuals` | `status`、`violations`、`generation` |
| 12 | `interpret-thread-specification` | `outcome`、`scope`、`generation` |
| 13 | `replay-reading-trace` | `changed`、`outcome` |
| 14 | `resolve-repair-case` | `status`、`report` |
| 15 | `review-reading-trace` | `review_sequence` |
