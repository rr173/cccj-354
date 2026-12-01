# 捐赠去向公开服务

社区互助站的分区捐赠去向公开服务：居民能看到物资流向，但多张表同时放出时
不能反推出受保护小楼（地块）的数量。Python + FastAPI + SQLite。

**隐私边界（只保证这一条）**：同一统计期、同一物资下，已公开行是不可收回的
方程。加入新批后，若任一受保护地块在任一数据版本上的数量能表示为公开行的
**有理线性组合**，整批拒绝。不利用非负性、整数性或任何外部信息做进一步推断，
也不声称提供更强的匿名。

## 数据模型

- `plots`：底层地块（代码、是否有住户、是否在"已审核允许任意精度发布"清单上）。
  辖区内地块互不重叠。**不存放住户姓名或门牌**。
- `materials` / `periods`：物资类、固定统计期（起止日期冻结）。
- `registrations`：后台登记的整数数量，键为 地块×物资×时期×数据版本。
  某版本一旦被公开批使用即冻结，只能登记新版本。
- `batches` / `batch_rows`：拟发布批与行。每行 = 地块集合 + 一个物资类 +
  覆盖住户的整数总量；**值只由后台按该版底层数据汇总**，调用者传 `value`
  字段会被 422 拒绝。一批的行可以重叠。
- `version_links`：相邻版本间的"同一未知量"链接（见更正）。

受保护地块 = 有住户且不在允许清单上的地块；允许清单上的地块视为已知量
（其数量可按任意精度公开）。无住户地块不属于保护对象。

## 发布检查

把所有已公开行 + 本批待发行看成未知数（受保护地块按版本）上的线性方程，
在 **Q 上**做精确高斯消元（`fractions.Fraction`）。若某个受保护未知量的
单位向量落在行空间内，它就能被唯一解出 → 整批拒绝（HTTP 409），报告给出：

- `derivable_plots`：可推出的地块及版本；
- `coefficients`：造成冲突的行（已公开的给**公开号** `PUB-*`，本批的给
  **待发编号** `TMP-*`）及其有理系数；
- `hint`：重提建议（只解释，不自动挑删除集）。

**重提**：`POST /batches/{id}/derive` 支持 ①只保留部分行 `keep_row_ids`；
②把**互不重叠**的候选行合并成一行 `merge_groups`（重叠合并会被 400 拒绝），
新行值由后台重新汇总。

## 显式更正批

数据更正不能覆盖公开号。对同统计期同物资可登记更正批
（`kind="correction"`）：

- `corrects_batch_id` 指向已公开的旧批；旧批的公开值原样保留；
- `data_version` 必须是大于被更正批、且未被占用的新版本；更新前后各按
  独立数据版本计算；
- `declared_unchanged` 声明未改动的地块；发布时核验**登记值确实不变**的
  才在相邻版本间视为同一未知量（`effective_unchanged`），该同一性沿连续
  版本传递（并查集传递闭包）；声明了但值变了的（`declared_but_changed`）
  及其余地块，旧新各按两个未知量处理；
- 行可带 `replaces`（旧批行的 row_id），公开后转为旧行公开号，可追溯到旧批；
- 更正批同样要通过线性检查：任何版本的保护地块都不得被解出。

## 冻结与凭证

发布时给每行分配公开号 `PUB-*`，并对 {公开号, 统计期及起止日期, 物资,
数据版本, 地块集合, 值} 计算 SHA-256 作为公开凭证。公开行不可改写、不可
删除；重复发布同一批返回 409。

## 并发

发布 = 检查 + 落库，整体在单个 `BEGIN IMMEDIATE` 事务内完成。SQLite 写锁
使并发发布串行化：两个管理员各自检查通过、合起来违法时，后到者在锁内基于
先到者**已提交**的行重新检查，因此**最多一个提交**（另一个收到 409）。

## 站点发放后台（单场）

`/counter/*` 是站点单场发放的后台流程（一个共享库存池），沿用地块与物资
编号。预约、实物库存与交付凭据**仅供后台操作，不进入公示**；预约只登记
业务单号 + 地块 + 物资 + 件数，**不登记住户姓名或门牌**。

- **入库批号** `stock_batches`：一种物资 + 整数件数 + 捐赠方允许发放的
  地块集合；`qty_on_hand` 为实物余量，只在交付时扣减。
- **预约** `reservations`：业务单号唯一。新预约必须能**一次承诺全量**，
  且保持所有旧预约当前可领量，否则整体拒绝（409，附当前可承诺量）。
  不同批号可合供一单，预约时无需指定批号。
- **承诺模型**：每次库存变化（入库 / 隔离 / 解除隔离 / 预约 / 取消 /
  交付）后，在同一事务内按**预约成功顺序**重算字典序最大可行承诺：
  先最大化最早一笔的可领件数，再在保持它的前提下最大化下一笔，依此
  类推；批号归属不落库、允许重新安排。
- **隔离 / 解除隔离**：只影响后续承诺，不动实存与已交付记录；响应附带
  当前仍待补货的预约清单。
- **取消**：只结束未交付部分——已交付保留，可领与待补货归零，释放的
  库存按顺序补给其他预约。
- **交付**：分次进行，每次给出实际批号及各自件数。批号必须合格（物资
  相符、地块在捐赠方允许范围）、有实存且未隔离；总量不超过该单当前
  可领量。试扣后若任一预约的剩余承诺无法兑现，**整次拒绝并回滚**，
  柜台可换其他批号重试。成功交付产生可查询凭据并扣减实存。
- **幂等交付**：`delivery_no` 为幂等键——同一交付号 + 同一预约 + 相同
  批号数量返回原凭据（HTTP 200）；同一交付号提交其他内容返回 409。
- **并发**：预约、交付、隔离等全部写操作在单个 `BEGIN IMMEDIATE`
  事务内完成检查 + 落库，按某个串行次序生效；失败不留部分扣减或承诺。

## 配箱后的定向召回后台（`/counter/packs`、`/counter/recalls`）

互助站常把同类物资拆开、跨批配箱再发放。捐赠方后来只召回**原批的一段**时，
站点需精确停发实际受影响的件数，并找出已领走这些物资的交付单。

### 追溯入库与位置号

`POST /counter/stock-batches` 可带 `traceable=true`。追溯批的每件物资有从
`1` 到入库件数的**批内位置号**；未启用追溯的批号照常使用，既有交付凭据与
报销关系不受影响。

### 配箱

`POST /counter/packs` 从多个**同类追溯批**按登记顺序取闭区间，装入一个新箱：

```json
{"pack_no":"PK-1",
 "lines":[{"batch_id":1,"pos_start":1,"pos_end":4},
          {"batch_id":2,"pos_start":6,"pos_end":8}],
 "batch_no":"BOX-1"}
```

- 新箱有自己的批号和从 1 开始的位置号，可继续被拆分；`batch_no` 缺省用配箱单号。
- 只允许取**当时可发放**的位置（未隔离、未被移走、未被召回停发）；同一位置
  只能取一次；成功后货从来源批移到新箱，**位置号保持原值**（部分移库/交付后
  仍可据此定位）。
- 新箱适用各来源批号允许发放地块的**交集**；交集为空则整单拒绝（409）。
- 若配箱（地块范围收窄）会使任一现有预约的可领量下降，**整单拒绝并回滚**。
- `pack_no` 为幂等键：同号同内容返回原结果（HTTP 200 +
  `idempotent_replay`），同号改内容返回 409。

### 召回

`POST /counter/recalls` 指定唯一通知号、**最初入库批**和该批的一个位置闭区间：

```json
{"notice_no":"RC-1","origin_batch_id":1,"pos_start":2,"pos_end":8}
```

- 命中该最初入库批及其**所有配箱衍生新箱**中仍现存的位置，这些位置停止发放
  和配箱。回执给出 `affected_batches`（现存批号 + 本批位置区间）与
  `affected_deliveries`（已领走命中位置的交付号、对应件数及位置）；
  两者按查询时的数据实时计算。`status` 为 `lifted` 的通知仍可查看其命中
  范围，但不再停发任何位置。
- 开启/解除通知时在同一事务内沿用柜台规则重算全部预约可领量
  （`backordered_orders` 给出仍待补货的预约）。
- 多张通知可以重叠：解除一张后，仍受其他通知约束的位置继续停发
  （`POST /counter/recalls/{通知号}/lift`）。柜台原有的整批隔离独立生效，
  与召回互不影响。
- 已交付的位置不在“现存”，不会被停发，也不会在解除后复现；`notice_no`
  幂等，同号改内容返回 409。
- 召回必须指向最初入库批（`pack_id` 为空的追溯批），不能指向配箱新箱。

### 追溯批的交付

交付时从该批**当前可发位置按位置号升序**取货；凭据的每行附
`positions`（实际交付的位置闭区间），可查。停发位置不会被交付。

### 规模与并发

位置始终以闭区间登记与运算（存在集合、召回停发集合、升序取货、来源映射
切片），录入、处理和存储开销以区间数与实际操作次数为单位，**不随单段件数
逐件增长**（示例：百万件连续批次仍只有常数条区间记录）。

配箱、交付、召回全部写操作在单个 `BEGIN IMMEDIATE` 事务内完成检查 + 落库，
按某个串行次序生效；失败的操作不留部分移库、交付或停发。

完整示例见 `python3 examples/recall_demo.py`。

## 专项资金报销结算（`/reimbursement/*`，仅后台）

捐赠方设立专项资金，报销互助站**已交付物资**的费用。本模块只读复用
`/counter` 的交付凭据作为报销依据，不修改交付/库存/预约，也不进入公示。

### 资助账户与双重占用

- **资助账户** `funding_accounts`：登记预算（整数分）、每件报销金额
  （整数分）与可报销的物资、地块范围。账户金额分三态：
  `amount_reserved_cents`（占用中）、`amount_spent_cents`（结案净额累计）、
  `amount_available_cents = 预算 − 占用 − 已支出`；件数同样分
  `qty_reserved` / `qty_reimbursed`。
- **报销单**：指定一个资助账户，每行给出 交付号 + 实际批号 + 本次件数；
  **费用只由后台计算** = 总件数 × 账户每件金额，调用者传费用字段会被
  422 拒绝。受理时逐行核验交付凭据真实存在、批号属于该凭据、物资与地块
  在账户范围内。
- **件数台账**：同一交付明细（交付号 × 批号）可分次向不同账户报销，
  但各账户 **占用 + 已报销** 的件数合计不能超过实际交付量。
- **整单成败**：受理在一个事务内同时占用这些件数和该账户的**足额预算**，
  件数或预算任一不足即整单拒绝（409，附当前可用量），不留任何部分占用。
- **撤单**：仅 `accepted` 状态（开付款指令前）可撤，撤单删除台账行并
  释放全部件数与预算占用；指令开出后撤单返回 409。

### 付款指令

开指令时一次性分配稳定付款号 `PAY-######` 与应付总额（=报销单费用），
报销单转为 `payment_issued`。**重取同一报销单的指令返回原指令**
（HTTP 200 + `idempotent_replay`），不会再次占用或产生第二次付款。

### 银行回执与对账状态机

回执通过 `POST /reimbursement/bank-receipts` 交接，`kind` 判别：
`debit`（扣款，带金额）、`reversal`（冲正，带金额与所指原扣款编号
`related_receipt_no`）、`closure`（结案，带该付款号下完整扣款/冲正
回执编号清单 `fact_ids`，零笔给空清单）。

- **乱序**：冲正可以先于它指向的扣款送达；结案也可以先到。缺少结案
  清单所列回执时状态保持 `open` 继续等待，**不释放任何额度或件数**。
- **幂等与冲突**：回执编号全局唯一。原样重送可重复接收（HTTP 200，
  不重复落事实）；同号改内容返回 409。一个付款号只允许一条结案回执。
- **对账异常**（状态 `exception`，原占用继续保留，财务在
  `/reimbursement/payments/exceptions` 可见）：
  - 冲正引用同一付款号以外的回执、或不指向一条扣款；
  - 每组累计冲正超过所指扣款（一条扣款可分次冲正）；
  - 所有扣款合计超过指令金额；
  - 出现结案清单之外的回执；**结案成功后**再传入清单外新事实同样报冲突。
- **完整有效结案**（`closed_ok`）：以 **扣款减冲正的净额** 入账，
  释放该单未实际支出的预算（占用预算 − 净额回到可用）。
  - 净额 **> 0**：整单交付件数全部记为已报销——银行回执无法指定哪
    几件对应差额；这些件数继续占用交付额度，不能重复申报。
  - 净额 **= 0**（含零笔结案、全额冲正）：预算全部释放，台账行删除，
    这些件数允许重新申报。

### 并发

申报、开指令、撤单、接收回执全部在单个 `BEGIN IMMEDIATE` 事务内完成
检查 + 落库，SQLite 写锁使这些操作按某个可确定的串行次序生效；任何
失败都整体回滚，绝不多付、多占或提前释放。

### 一笔接收乱序回执后完成报销的用法

设交付凭据 `D-9`（批号 `7`）已交付 4 件，账户 `F1` 每件报销 100 分。
报销单 `RB-9` 受理后开得付款号 `PAY-000009`，应付 400 分。银行回执
**乱序到达**（结案最先、冲正先于扣款），按送达顺序依次 POST：

```bash
# ① 结案先到：列出完整事实，但当前一条都没到 -> open，继续等待、不释放
curl -X POST .../reimbursement/bank-receipts -d '{"kind":"closure",
  "receipt_no":"BK-CL","payment_no":"PAY-000009",
  "fact_ids":["BK-D1","BK-D2","BK-R1"]}'

# ② 冲正先于它指向的扣款 BK-D2 送达（50 分）-> 仍 open
curl -X POST .../reimbursement/bank-receipts -d '{"kind":"reversal",
  "receipt_no":"BK-R1","payment_no":"PAY-000009",
  "amount_cents":50,"related_receipt_no":"BK-D2"}'

# ③ 第一条扣款 300 分 -> 仍 open（清单里的 BK-D2 未到）
curl -X POST .../reimbursement/bank-receipts -d '{"kind":"debit",
  "receipt_no":"BK-D1","payment_no":"PAY-000009","amount_cents":300}'

# ④ 最后一条扣款 100 分到达，事实齐备且全部合法 -> closed_ok
#    净额 = 300 + 100 − 50 = 350 分；4 件全部已报销，50 分预算释放
curl -X POST .../reimbursement/bank-receipts -d '{"kind":"debit",
  "receipt_no":"BK-D2","payment_no":"PAY-000009","amount_cents":100}'

curl .../reimbursement/payments/PAY-000009
# -> reconciliation_status="closed_ok", net_amount_cents=350
```

同号回执原样重送返回 HTTP 200（幂等）；同号改内容返回 409；结案后再
传清单外新事实，付款转为 `exception` 并出现在异常看板，原入账不回滚。
完整脚本见 `python3 examples/reimbursement_demo.py`。

## 运行

```bash
pip install -r requirements.txt
uvicorn disclosure.main:app --port 8000        # 数据库路径用 DD_DB_PATH 指定
python3 -m pytest tests/ -q                    # 84 个端到端测试
python3 examples/demo.py                       # 公示场景演示
python3 examples/counter_demo.py               # 站点发放场景演示
python3 examples/recall_demo.py                # 配箱与定向召回演示
python3 examples/reimbursement_demo.py         # 报销结算与乱序回执演示
```

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/plots` `/materials` `/periods` | 登记地块 / 物资类 / 固定统计期 |
| PATCH | `/plots/{id}` | 调整 有住户 / 允许清单 标记 |
| POST | `/registrations` | 后台登记底层整数数量（按版本，已公开版本冻结） |
| GET | `/registrations` | 查询登记值 |
| POST | `/batches` | 建拟发布批（普通或更正），后台汇总行值 |
| POST | `/batches/{id}/validate` | 只读预检（建议性，判定以发布为准） |
| POST | `/batches/{id}/publish` | 事务内重检并发布；冲突返回 409 + 报告 |
| POST | `/batches/{id}/derive` | 选部分行 / 合并不重叠行后重提 |
| GET | `/batches` `/batches/{id}` | 批次列表 / 详情（含拒绝报告） |
| GET | `/public/rows` `/public/rows/{公开号}` | 公开端：冻结的行与凭证 |
| POST | `/counter/stock-batches` | 入库批号：物资 + 件数 + 捐赠方允许地块（可 `traceable`） |
| GET | `/counter/stock-batches` `/counter/stock-batches/{id}` | 批号列表 / 详情（含实存与隔离状态） |
| POST | `/counter/stock-batches/{id}/quarantine` `/unquarantine` | 隔离 / 解除隔离（附待补货预约清单） |
| POST | `/counter/reservations` | 预约（业务单号）；不能全量承诺则 409 |
| GET | `/counter/reservations` `/counter/reservations/{单号}` | 原约 / 已交付 / 当前可领 / 仍待补货 |
| POST | `/counter/reservations/{单号}/cancel` | 取消未交付部分，释放库存 |
| POST | `/counter/deliveries` | 分次交付（幂等键 `delivery_no`），成功给凭据；追溯批附实际位置 |
| GET | `/counter/deliveries` `/counter/deliveries/{交付号}` | 凭据查询（可按单号过滤） |
| POST | `/counter/packs` | 配箱（幂等键 `pack_no`）：跨追溯批取位置区间装入新箱 |
| GET | `/counter/packs` `/counter/packs/{配箱单号}` | 配箱记录查询 |
| POST | `/counter/recalls` | 召回通知（幂等键 `notice_no`）：按最初入库批位置区间停发 |
| GET | `/counter/recalls` `/counter/recalls/{通知号}` | 通知详情（受影响现存批号/位置、交付号/件数） |
| POST | `/counter/recalls/{通知号}/lift` | 解除通知；仍受其他重叠通知约束的位置继续停发 |
| POST | `/reimbursement/accounts` | 登记资助账户：预算/每件金额（整数分）+ 可报销物资、地块 |
| GET | `/reimbursement/accounts` `/reimbursement/accounts/{id}` | 账户列表/详情（占用、已支出、可用金额与件数） |
| POST | `/reimbursement/claims` | 受理报销单（交付号+实际批号+件数；费用后台计算，双重占用，不足整单拒） |
| GET | `/reimbursement/claims` `/reimbursement/claims/{单号}` | 报销单查询（可按账户过滤） |
| POST | `/reimbursement/claims/{单号}/cancel` | 开指令前撤单，释放全部件数与预算占用 |
| POST | `/reimbursement/claims/{单号}/payment` | 开/重取稳定付款指令（重取 200 幂等，不二次付款） |
| POST | `/reimbursement/bank-receipts` | 接收扣款/冲正/结案回执（乱序、幂等；同号改内容 409） |
| GET | `/reimbursement/payments` `/reimbursement/payments/{付款号}` | 付款结案状态与全部回执（可按状态过滤） |
| GET | `/reimbursement/payments/exceptions` | 对账异常看板（异常期间原占用保留） |
