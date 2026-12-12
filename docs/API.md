# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 排种板走刀单动作

| 动作 | 用途 |
| --- | --- |
| plan-seed-plate-feed | 按板号、两根丝杠（螺距/线数/可选图注行程）与 24 孔工票开走刀单 |
| record-drilled-holes | 按板号补录已钻孔的连续前缀（实测毫米位置与实用挡次） |
| continue-seed-plate-feed | 从最后钻成的孔与当前挡续排，越限或接不上接缝则转返工 |
| read-seed-plate-feed | 按板号回读订单状态、实测孔与当前方案（只读，并发查单） |

走刀单响应含 `status`（planned/cannot_machine/rework/complete）、`starting_gear`、
`gear_changes`、`worst_deviation_mm`、`pareto_front`、逐孔的位置/目标/公差/偏差，
以及图注行程与计算导程的残差核对。取舍规则为先最小化最远孔偏差，再最小化换挡次数。
丝杠导程按螺距乘线数计算，英寸与毫米换算等价；接缝必须精确到达，循环小数以 `~` 标注
其 20 位有界值。409 表示同板号工票或实测记录冲突，422 表示孔数、前缀、单位等参数非法。
