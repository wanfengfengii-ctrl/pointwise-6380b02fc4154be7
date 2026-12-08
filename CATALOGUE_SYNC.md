# 节目单接收

接收端以固定编号首次领取节目单，之后按该端已确认的位置补领变化。所有业务请求使用与 README 相同的 JSON POST 约定。运行清单登记了启动、核验和演示入口。`GET /ready` 可查服务是否就绪。

| 请求路径 | JSON 请求字段 | HTTP 200 字段 |
| --- | --- | --- |
| `/catalogue/snapshot` | `receiver_id` | `items`, `cursor` |
| `/catalogue/changes` | `receiver_id`, `batch_id` | `changes`, `to_cursor` |
| `/catalogue/ack` | `receiver_id`, `batch_id` | `to_cursor` |

`receiver_id` 和 `batch_id` 沿用现有业务号规则。`items` 采用普通节目单的条目格式。首次快照同时建立接收端的起点，其 `cursor` 标示已涵盖的变化。该端以后取快照仍返回第一次的条目和截点。截点值由服务生成。

`changes` 是按生效顺序排列的条目，每项含 `programme`、`revision_id`、`action`。首排使用 `publish`，节目换入新修订使用 `replace`。录音撤下进入待核时，只为当时可见且引用该录音的当前修订记一次 `hide`。即使清源已完成，只有公共确认撤下实际停用当前修订时才记 `down`。已被换走的修订不再补记 `down`。启用前已存在的节目按当前可见性进入首次快照，启用前的变化不补录。

非空批按批号固定，重复领取返回原变化及 `to_cursor`，随后发布的变化留给后续领取。每端至多有一个待确认的非空批。空查返回空数组和该端的确认位置，其批号仍可用于下一次领取。确认只推进到该批 `to_cursor`。重复确认返回该批原末位，接收端已经确认到的更远位置保留。已成功的快照、非空批和确认可在服务重开后复领。

未知接收端或未知批号返回 404。使用已归属另一端的批号，或本端已有待确认非空批时另取新号，返回 409。确认指定的是曾实际交付的非空批。

## 两次值班演练

源 A 为 `ABCD`，源 B 为 `DEFG`。在同一个节目上，R1 只取 B 的 `[1,3)`，R2 依次取 A 与 B 的 `[1,3)`，R3 再只取 B 的 `[1,3)`。

- 接收端先领取含 R1 的快照。R2 换入后，撤下 A，在待核阶段重开服务。此时首次接入的另一端拿到空快照。接着换入 R3，再确认撤下 A。原端补领 `replace R2`、`hide R2`、`replace R3`，新端只补领 `replace R3`。两端复领的初次快照各自保持原样。
- 另办一次，让 R2 留任。待核隐去批的 HTTP 回包丢失后，先清除原录音，暂缓公共确认。此时另一端查询仍没有下架条目。公共确认后重开，原端按原批号复领仅含 `hide R2` 的原批，确认后才领取 `down R2`。重复撤下不新增条目，重新确认旧批不改变后续领取位置。

`python3 -B -m unittest -v examples.catalogue_sync.CatalogueV1Tests` 在原有接口上演练撤下阶段和后续换版。功能完成后，`python3 -B -m unittest -v examples.catalogue_sync.CatalogueDeliveryTests` 用 HTTP 请求核验上述交付结果并打印实际变化。原业务回归入口仍为 `python3 -B check_project.py`。
