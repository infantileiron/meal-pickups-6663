# 邻炉共享·面包余量预约到点

社区 5 家面包房的志愿者按品类、距离和领取班次发布余量。停电闭店和临时志愿者缺岗会撤销窗口，接线员需即时迁移已预约的领取人。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app operate examples/relocation-recommend.json --key relocation-rec
python3 -m app operate examples/relocation-confirm.json --key relocation-confirm
python3 -m unittest
```

正常样例首条结果为 `MP-01`。异常样例命令报告结构化输入错误。

停电批量换窗：`operation.json` 先登记西街站闭店（代次变为 2），随后 `relocation-recommend.json` 对全部受影响预约一次性求推荐——能换的整单换，品类、份数与原有距离（默认 3 km）和开始时段差（≤90 分钟）限制照旧；无去处的预约保留原窗口；目标函数先最大化换窗预约数、再最小化换窗总距离。推荐只读，确认前普通预约照常订；`relocation-confirm.json` 携带推荐方案由接线员确认后整批原子迁移。余量或闭店变化导致推荐改变时确认返回 409 并附新方案，需重新确认；同一 `--key` 的超时重试读回原结果，不重复迁移。

## 业务流程

- 15:30 读取合作门店口径，确认日末面包按批次领用。
- 16:00 以位置、面包类型和可到时段查询，查看三路召回来源。
- 16:05 为家庭 HN-18 预约两份当天面包并返回窗口编号。
- 16:15 收到西街站 18:00 前临时闭店通知，在线检索立即隐藏该窗口。
- 16:18 在附近窗口有效空量内迁移已预约件数，原预约号码保留。
- 16:30 志愿者把新窗口、地址与预约号一次发给领取人。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。
