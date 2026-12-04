# HTTP 字段

启动前设置 CATALOG_VIEWER_TOKEN、CATALOG_EDITOR_TOKEN 和 CATALOG_PUBLISHER_TOKEN，三个值须各不相同且至少 24 字符。
通过 Authorization: Bearer … 传递凭据。服务监听回环地址时，可直接从同机调用。各角色可用 CATALOG_<ROLE>_ACTOR 绑定稳定业务账号。

| 方法 | 路径 | 输入或作用 |
|---|---|---|
| GET | /healthz | 运行时版本、SQLite 日志模式和当前发布 |
| GET | /v1/profile | 项目场景、查询样例和操作名称 |
| POST | /v1/search | query 对象和可选 observe 布尔值，记录曝光后返回 impression_id |
| POST | /v1/feedback | impression_id、item_id、event |
| GET | /v1/deltas | after、ceiling、limit，游标页只含变更元数据 |
| GET | /v1/releases | 版本、策略摘要和草稿状态 |
| POST | /v1/preview | revision、可选 examples 数组 |
| POST | /v1/ingest | 一个或多个具备 id 和单调 sequence 的 events |
| POST | /v1/stage | policy 对象 |
| POST | /v1/publish | revision、expected_generation、可选校验字段 |
| POST | /v1/rollback | expected_generation、target_generation |
| POST | /v1/operate | command、payload、expected_generation |
| GET | /v1/audit | after |
| GET | /v1/measurements | generation |

变更请求需指定 Idempotency-Key。同账号使用相同键重放内容会读回原结果。换内容须换键。
输入错误、未授权、版本冲突分别返回 400、401/403、409。错误响应带 error 和 message。

## 停电批量换窗

停电闭店通过 `blackout_shop` 发布后（见 `examples/operation.json`），用 `/v1/operate` 走两个阶段；命令同样可经 `python3 -m app operate <文件> --key <键>` 调用。

1. `recommend_relocations`（viewer 可调用，只读）：`payload` 可带 `minute` 与 `max_extra_km`（0.1–15，默认 3）。服务端把所有与闭店时段重叠的窗口内预约作为一批，按“先最大化换窗预约数、再最小化换窗总距离”求精确最优整单方案。每张预约整单迁移、品类与份数不变，并沿用单张 `transfer_pickup` 的距离与开窗外开始时间差 ≤90 分钟限制；放不下的预约列入 `kept` 并保留原窗口。响应 `response` 含 `plan_id`、`decision_digest`、`moves`、`kept`、`moved_tickets`、`total_distance_km`；外层 `generation` 作为确认时的 `expected_generation`。推荐不写状态，确认前普通预约照常下单，检索看到的仍是整批换窗前的余量。
2. `confirm_relocations`（editor/publisher）：`payload` 为 `{"plan": <上一步 response>, "minute": ...}`。服务端在同一写事务内按最新余量与闭店重新校验并整批原子迁移，多个目标的累计份数不得超过当前余量。若余量或闭店变化使最优推荐改变，返回 409 `conflict`，`details.reason="recommendation_changed"` 且 `details.plan` 是新推荐，接线员据此重新确认；若提交的方案已全部落地（超时后换键或直接重放），返回 `status="already_confirmed"` 且不产生变更。

确认请求与其他变更一样必须带 `Idempotency-Key`：同一键、同一内容的超时重试直接读回首次结果，不会重复迁移；新预约与换窗并发时由发布代次 CAS 与写事务串行化，失败方收到 409 后按最新代次重算。`examples/relocation-recommend.json` 与 `examples/relocation-confirm.json` 是种子数据上的成对样例（需先执行 `examples/operation.json`）。

也可用统一命令 `batch_relocation`，在 `payload.action` 取 `recommend` 或 `confirm`；`plan_relocations`、`recommend_transfers`、`confirm_transfers`、`apply_relocation_plan` 等名称是上述两命令的等价别名。
