# 绷幕器材间·巡演底衬布卷借用索引

九人巡演后勤组为剧场补领底衬布卷。供方陆续回传布卷尺寸、换库和撤销事件，师傅需要按实物宽度、下个装台时段及车库分配本次借用。

## 本地运行

运行环境为 Python 3.11.2。只使用标准库，SQLite 以 WAL 模式保存状态。

```sh
python3 -m app seed
python3 -m app demo
python3 -m app deltas --limit 4
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m unittest
```

正常样例首条结果为 `BT-104`。异常样例命令报告结构化输入错误。

## 业务流程

- 07:50 接收 backing_feed_06.json 的布卷上线和属性变动。
- 08:05 以黑色斜纹、宽 145 厘米、可用长 15 米查找 10:00–11:00 底衬。
- 08:10 后台登记一笔早到晚达的旧事件，仅留其拒收理由。
- 08:15 将 BT-104 撤离，并验证较旧的上架记录无法复活。
- 08:20 若新投影切换涉及坏数据，将读取指针拨回前一索引水位。
- 08:30 再核已撤与已借布卷仍不可借，将本班候选交给装台组。

## HTTP 服务

设置三个不同的 CATALOG_*_TOKEN 后运行 `python3 -m app serve --seed`。使用 Docker 时，也可运行 `docker compose up --build`。默认绑定同机的 8000 端口。

可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 找布成功率报表（按取货库）

独立的报表子包 `app.reporting`，用单独的 SQLite 库回放搜索与回执，口径与封账规则见
[报表口径说明](docs/reporting.md)。空手班次计入分母、选中后撤回算失败、重复回执只算一次；
成功按实际取货库、失败按搜索填写库归属，已封账批次不受迟到回执与回滚影响。

```sh
python3 -m app.reporting ingest B11 examples/reporting-events.jsonl
python3 -m app.reporting report B11 --basis mixed   # mixed(默认)|requested|actual
python3 -m app.reporting retract <event_id>          # 换版/回滚
python3 -m app.reporting seal B11                    # 封账冻结
python3 -m app.reporting benchmark --searches 300000 --receipts 900000 --seal
```

30 万搜索、约 90 万回执规模下，月底汇总（读增量计数）在 1 秒内、峰值内存低于 160 MiB；
全量重放作为回滚/审计校验路径，并与增量结果交叉对账。
