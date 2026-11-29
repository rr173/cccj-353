# 手语工作坊入课门槛服务

用 Python + FastAPI + SQLite 实现的后端：不识别手势，只做**老师登记观察证据**，
按社区动作规范判断某个学生能否进入某场工作坊，并管理入课码、签到与事后重核。
在此之上提供**整单预约与课时券**：开课前即可确定席位和课时够不够，实际签到才扣课时。

```
python3 -m pip install -e '.[test]'
python3 -m pytest
uvicorn app.main:app --reload      # http://127.0.0.1:8000/docs
```

数据库默认 `data/workshop.sqlite3`（首次启动自动建表）。`app.main:create_app(db_path)` 可以指定路径。
预约相关的新表全部 `CREATE TABLE IF NOT EXISTS`，旧版本建的数据库打开后自动补表、数据不动。

## 领域模型

| 概念 | 表 | 要点 |
| --- | --- | --- |
| 社区 | `communities` | 每个社区自己的动作版本规范 |
| 词义 | `senses` | 关键词义，如 `APPROVE` |
| 社区规范 | `community_sense_norms` | 某词义在该社区**整套**可接受动作版本；带 `effective_from`（生效）与 `published_at`（公布） |
| 课次 | `sessions` | 工作坊的一次开班，`starts_at` 即规范基准与签到有效期判定基准 |
| 门槛 | `session_gates` / `gate_groups` / `gate_group_senses` | 一个门槛有若干**候选组**，任一组满足即可；组内列出**不同词义**，必须全部掌握 |
| 观察回合 | `observations` / `observation_candidates` | 一次录像或现场评估；可带多个候选词义；同一回合在同一组内最多贡献一个词义 |
| 入课码 | `admission_codes` + `admission_code_evidence` | 开班前凭合格证据签发；附当前所用证据快照 |
| 签到 | `checkins` + `checkin_evidence` | 签到时重核并**冻结**实际使用的证据；永不改写 |
| 依据审计 | `gate_evaluations` + `gate_evaluation_evidence` | 每次签发/重核/签到都落一条不可变依据记录 |
| 补练目标 | `remediation_goals` | 重核失败时指出缺哪（些）词义及其原因 |

### 求解规则

* 每个门槛**任一候选组**满足即通过；一个组内的词义必须全部命中。
* 一个词义由一条观察回合的某个候选（词义 + 动作版本）满足；版本必须在本场社区规范的可接受集合中。
* **同一观察回合在同一组内最多用于一个词义**（证据共用冲突）；跨门槛/跨组可以复用。
* 失败诊断区分：`no_norm`（社区没发规范）、`no_candidate`（没证据）、
  `form_not_accepted`（版本不被接受）、`expired`（判定时刻不在有效期）、
  `shared_evidence`（只能共用同一回合）。`shared_evidence` 会给出最小冲突词义集合、
  共用回合编号与成对冲突，`remediation_targets` 给出补练目标。

## 时点规则

* **提前查询**：证据有效期按 `max(评估时刻, 开班时刻)` 判断，即“到开班时是否还有效”。
* **规范基准**：开班时刻已生效且已公布（`effective_from <= starts_at` 且
  `published_at <= starts_at`）的最新版本。开班之后才生效的规范不追溯本场。
* **已签到**：证据与依据已固定，后续规范或勘误都不作废、不改写。
* **已签码未签到**：按开班日已公布的有效规范 + 签到时刻未过期的证据重核。
  有替代证据则换用并保住码（返回 `kept` 与新的证据组合）；确无分配才停发（`revoked`），
  并写入补练目标。已停发的码不会被静默复活，需重新签发。
* **勘误**：作废整条观察或单个候选词义，或给同一回合补登其他候选词义。
  未签到码立即重核；已签到只报告 `checkin_frozen`，不追溯改写。

## 并发与可解释性

所有写操作在 SQLite `BEGIN IMMEDIATE` 事务里串行化。签到与勘误并发时：

* 签到先提交 → 冻结证据，勘误报告命中已冻结记录（`checkin_frozen`）；
* 勘误先提交 → 入课码被停发，签到被拒（`422 gate_not_satisfied`）。

两种结果都由 `gate_evaluations` 记录“当时使用了哪些观察、哪套规范、哪个判定时刻”。
`GET /admission-codes/{code}` 的 `basis_history` 直接列出该码历次评估的依据。
`gate_evaluations.evaluated_at` 是业务判定时刻，`recorded_at` 是服务器实际写入时刻，
因此并发测试里人为设定的同一时刻也能区分先后。

## 主要接口

```
POST /communities | /senses | /teachers
POST /norms                       # 发布社区动作规范（含生效/公布时刻）
GET  /norms?community=C1&sense=APPROVE
POST /workshops | /sessions
POST /sessions/{id}/gates         # {"groups": [["APPROVE","THANK"],["HELLO"]]}
GET  /sessions/{id}/plan          # 只读计划，绝不签发/领取入课码

POST /observations                # 老师登记观察（一次录像/评估回合）
POST /observations/{id}/candidates            # 补登同回合的其他可能词义
POST /observations/{id}/void                  # 整条勘误作废
POST /observations/{id}/candidates/{cid}/void # 单个候选作废
GET  /students/{sid}/observations

GET  /sessions/{id}/students/{sid}/evaluation?at=...   # 只读预检，不固定证据
GET  /evaluations/{id}

POST /sessions/{id}/admission-codes   # 开班前签发；失败 422 并给出补练目标
GET  /admission-codes/{code}
POST /admission-codes/{code}/revalidate
POST /sessions/{id}/revalidate

POST /sessions/{id}/check-ins         # 必须出示入课码；重核后冻结证据
GET  /check-ins/{id}
GET  /sessions/{id}/check-ins
GET  /students/{sid}/remediation?session_id=...
```

## 整单预约与课时券

```
POST /sessions/{id}/booking-config    # 教务启用预约：席位数、所需整数课时、签到截止时刻
GET  /sessions/{id}/booking-config    # 配置与占用（booked/checked_in/remaining_seats）

POST /voucher-batches                 # 发券：批次号、整数课时、可用社区（空=跨社区）、到期时刻
GET  /students/{sid}/vouchers         # 各批次课时、已实扣、剩余

POST /booking-orders                  # 整单预约：{"request_id","student_id","session_ids":[...]}
POST /booking-orders/{id}/reschedule  # 改签：{"request_id","session_ids":[...]}（空清单退全部未开课）
GET  /booking-orders/{id}             # 订单查询：各场状态 + 已签到场次的扣券明细
```

规则要点：

* **启用预约**：仅在场次开课前、且没有任何签到记录时可启用；未启用的场次继续走原流程。
* **整单生效**：创建/改签都校验全部场次的席位与该学生全部未签到预约（跨订单一起考虑、
  可重新安排用哪批券）的课时保证；任一不满足即整体回滚，原订单、席位、课时承诺都保留。
  失败原因用错误码区分：`seats_insufficient`（席位不足）、`hours_insufficient`（课时不足）、
  其余 400/404/409/422 为请求不合法（未启用、已开课、重复场次、一单一场多约、请求号冲突等）。
* **幂等**：创建与改签的成功请求按 `request_id` 记账；同号同内容重发返回原结果、不重复
  预订或退订；同号不同内容返回 409。
* **改签**：清单只管辖未开课场次；已开课场次照旧；清空清单退掉全部未开课席位。
* **课时券**：每场可由多个适用批次合付；券须在该场开课时仍有效（恰在开课时到期也可用）。
  已实扣的课时（`checkin_voucher_usage`）不可换券或返还。
* **签到**：启用预约的场次从开课到签到截止（含截止时刻）才可签到，且须本人持有有效预约；
  入课码与学习证据照常重核。签到成功与签到同一事务记下各批次实扣量——在不破坏其他有效
  预约课时保证的前提下，尽量先扣最早到期的券，同一到期时刻按批次编号升序。逾期未签到的
  预约结束并释放课时与席位。签到重试返回原记录、不再扣。
* **重核不过**：拒绝照原流程记录（评估与补练目标照写），但预约保留、本次不扣课时、入课码
  不停发，学生可在截止前凭合格入课码再试（未启用预约的场次仍按原流程停发该码）。

### 用法示例

```bash
# 教务启用预约：20 个席位、每场 2 课时、10:00 截止签到
curl -X POST localhost:8000/sessions/1/booking-config -H 'content-type: application/json' -d '{
  "seats": 20, "hours_required": 2, "checkin_deadline": "2026-12-20T10:00:00Z",
  "enabled_by": "admin"}'

# 发券：B-001 限 C1 社区 4 课时；B-002 跨社区 2 课时
curl -X POST localhost:8000/voucher-batches -H 'content-type: application/json' -d '{
  "batch_no": "B-001", "student_id": "S1", "hours": 4,
  "communities": ["C1"], "expires_at": "2027-01-01T00:00:00Z"}'

# 整单预约两场（请求号 R-100 幂等）
curl -X POST localhost:8000/booking-orders -H 'content-type: application/json' -d '{
  "request_id": "R-100", "student_id": "S1", "session_ids": [1, 2]}'

# 改签：只保留第 2 场并加第 3 场（已开课场次照旧）
curl -X POST localhost:8000/booking-orders/1/reschedule -H 'content-type: application/json' -d '{
  "request_id": "R-101", "session_ids": [2, 3]}'

# 订单查询：各场状态与已签到场次的扣券明细
curl localhost:8000/booking-orders/1
```

## 社区间课时券结算、月结与到账登记

社区 A 发的课时券可以在社区 B 上课。签到实扣后，A 要向 B 支付教学费。本节接口让财务
知道**每对社区该往哪个方向付多少、还欠多少**，并能从月结单一路追溯到实际扣券记录。

### 规则要点

* **批次登记**：财务为券批次登记发券社区与每课时结算价（正整数分）。
  登记后固定，重复登记返回 409；旧批次（已产生实扣的）也可以在之后补登记。
  登记前该批次产生的实扣保持 `pending_registration`，并**阻止封账**。
* **只算异地实扣**：授课社区取自签到场次所属工作坊。教学费只来自
  `checkin_voucher_usage`（签到时的实际扣券），且发券社区 ≠ 授课社区。
  只有预约、签到失败都不产生教学费。同一场用了几批券，就分别归到相应发券方。
* **争议**：财务可针对一条实扣提出争议，结案时确认应结算总课时（0 ~ 实扣量）。
  同一条实扣同时只能有一笔未结争议，结案后可再提。未结案期间暂缓该条的新增结算
  （已封账金额仍然有效）；结案只改变中心之间应结的教学费，学生的签到、实扣量、
  券余额与预约照旧。
* **封账**：财务一次性登记首个账月，之后按 UTC 自然月依次封账，只能封已经结束的月份。
  实扣按签到时刻归属账月；早于首月的实扣纳入首月。
  封账时结入「截至该月月末已发生、目前可结算的实扣」与「以往已封金额」之间的
  **非零差额**——错过原月份才入库、才结案或确认新金额的实扣，按此规则进入后续
  尚未封账的月份。每条差额注明扣券记录、原签到月份与本次有正负号的金额。
  每对社区把当月两个方向的款项相抵，出具一条净付款指令，抵成零也保留明细。
  重复封同月取回原单；日后的更正只会在后续账月追加带符号的差额，绝不改写原单
  与到账历史。
* **到账**：财务按外部付款编号、付款方向和正整数分金额登记。同一方向可分次付款，
  也可一次结清多个账月，按最早尚欠的月结单依次抵扣（FIFO）。拒绝超额付款；
  同编号同内容重发返回原分摊，不同内容返回 409。付款方向取月结单相抵后的净方向，
  另一方向的后续账单有自己的应付款，不能冲掉旧单的到账或未付款项。
* **并发**：封账、争议处理与到账登记都在 `BEGIN IMMEDIATE` 事务中串行化，
  结果与某个串行次序一致。

### 结算接口

```
POST /voucher-batches/{batch_no}/settlement   # {"issuer_community","price_per_hour_fen","registered_by"}
GET  /voucher-batches/{batch_no}/settlement
GET  /batch-settlements

GET  /settlement/deductions?before_month=2026-06&student_id=S1&status=unsettled
GET  /settlement/deductions/{usage_id}        # 实扣 → 签到、券批次、历次月结明细、争议

POST /settlement/deductions/{usage_id}/disputes          # 提出争议
GET  /settlement/disputes?status=open&usage_id=...
GET  /settlement/disputes/{dispute_id}
POST /settlement/disputes/{dispute_id}/resolve           # {"settled_hours": 0, ...}

GET  /settlement/months                       # 已封账月与下一个可封月
GET  /settlement/months/{YYYY-MM}/preview     # 将写入的差额与阻断项（只读）
POST /settlement/months/{YYYY-MM}/close       # {"closed_by", "at"}；重复封同月取回原单
GET  /settlement/months/{YYYY-MM}

GET  /settlement/statements?month=...&community=C1&outstanding_only=true
GET  /settlement/statements/{statement_id}    # 净额、已付、未付、到账分摊与明细
GET  /settlement/balances?community=C1        # 每对社区两方向的应计/已付/未付与净欠款

POST /settlement/payments                     # {"external_ref","from_community","to_community","amount_fen"}
GET  /settlement/payments?community=C1
GET  /settlement/payments/{external_ref}
```

### 用法示例

```bash
# 财务登记券批次 B-001：发券社区 C1，每课时 500 分（正整数分，登记后固定）
curl -X POST localhost:8000/voucher-batches/B-001/settlement \
  -H 'content-type: application/json' \
  -d '{"issuer_community": "C1", "price_per_hour_fen": 500, "registered_by": "finance"}'

# 查看一条实扣的结算状态（pending_registration / unsettled / settled /
# no_fee / deferred_dispute）与可追溯的月结明细
curl localhost:8000/settlement/deductions/1

# 财务对一条实扣提出争议，结案时确认应结算 0 课时（不超过实扣量）
curl -X POST localhost:8000/settlement/deductions/1/disputes \
  -H 'content-type: application/json' -d '{"reason": "学生实际未到场", "opened_by": "finance"}'
curl -X POST localhost:8000/settlement/disputes/1/resolve \
  -H 'content-type: application/json' -d '{"settled_hours": 0, "resolved_by": "finance"}'

# 封首个账月 2026-06（此后按 UTC 自然月依次只能封 2026-07、2026-08……）
curl -X POST localhost:8000/settlement/months/2026-06/close \
  -H 'content-type: application/json' -d '{"closed_by": "finance"}'

# 查询每对社区的方向与欠款
curl localhost:8000/settlement/balances
# 查询月结单：净额、已付、未付、到账分摊与可追溯到扣券记录的明细
curl localhost:8000/settlement/statements/1

# 登记到账：C1 → C2 付款 1200 分，按最早尚欠月结单依次抵扣
curl -X POST localhost:8000/settlement/payments \
  -H 'content-type: application/json' -d '{
    "external_ref": "BANK-20260701-001", "from_community": "C1",
    "to_community": "C2", "amount_fen": 1200, "recorded_by": "finance"}'
```

### 关键返回字段

* 实扣视图：`usage_id`、`checkin_id`、`batch_no`、`checked_in_at`、`checkin_month`、
  `deducted_hours`、`issuer_community`、`teaching_community`、`price_per_hour_fen`、
  `settlement_status`、`payer_community` / `payee_community`、`target_hours`、
  `settled_amount_fen`、`pending_delta_fen`、`missing`（待补登记项）、`open_dispute_id`。
* 月结单：`lines`（每条含 `usage_id`、`checkin_id`、`checkin_month`、`settled_hours`、
  `deducted_hours`、`price_per_hour_fen`、带正负号的 `amount_fen`、方向与双方社区）、
  `low_to_high_fen`、`high_to_low_fen`、`net`（相抵后的净付款指令）、
  `paid_fen`、`outstanding_fen`、`allocations`（到账分摊）。
* 封账阻断：`409 settlement_blocked`，`details.blockers` 列出签到早于账月结束、
  尚无法确定发券方或单价的实扣。
* 超额付款：`409 overpayment`，`details.outstanding_fen` 为该方向尚欠金额。

## 目录

```
app/db.py          SQLite schema 与建模说明
app/service.py     领域逻辑：规范解析、求解调用、签发/签到/重核/勘误、预约与课时券
app/solver.py      证据分配求解器与失败诊断（纯函数，可单测）
app/hours.py       课时保证求解器：可行性（最大流）与签到扣量规划（纯函数，可单测）
app/main.py        FastAPI 路由与错误映射
app/settlement.py  社区间结算：批次登记、实扣视图、争议、月结、账单、到账分摊
app/timeutil.py    统一 UTC 定宽时间字符串（文本序 = 时间序）
tests/             门槛求解、入课码流程、并发、API 契约、整单预约与课时券、社区间结算
```

