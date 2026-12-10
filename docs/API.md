# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| GET | /v1/inventory-count | 跨趟盘点数（`limit` 1–100、可选 `inventory_version`） |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 换标与盘点新增动作

| 动作 | 用途 | 关键响应 |
| --- | --- | --- |
| `inventory-count` | 跨所有流最新帧的全批次盘点（只读快速路径） | `catalog_box_count`、`trip_count`、`observed_box_count`、`unknown_box_count`、`unknown_boxes[].trips/sightings`、`boxes`、`open_incidents_by_rule` |
| `list-inventory-incidents` | 按目录版本汇总带异常的流；跨趟按 `(rule,subject)` 去重 | `total_open_incidents`（去重后）、`per_stream_open_incident_sum`、`unknown_box_count`、`unknown_boxes` |
| `plan-relabel-inspection` | 对换标单（多套新旧号对照+概率）逐档求最小期望开盒数并给决策树 | `tiers[].minimum_expected_openings`、`recommendation`、`selected_cap`、`policy`、`checklist` |
| `record-box-openings` | 入账一笔（可能晚到的）开盒记录，含读到的旧号与校准状态 | `accepted`、`replayed`、`calibration_state` |
| `list-box-openings` | 按 `box` 或 `limit` 查开盒台账 | `records` |
| `preview-calibration-holds` | 按借取站点条件预检将被扣下的校准风险盒 | `withheld_count`、`calibration_holds` |

`recall-bikeway-count-kits` 的响应新增 `calibration_holds`；
`release-survey-kit` 在晚到记录使候选盒校准存疑时返回
`409 calibration_hold`。完整业务说明与数值见
[换标查验方案](RELABEL-INSPECTION.md)。
