# 手语工作坊入课门槛服务

用 Python + FastAPI + SQLite 实现的后端：不识别手势，只做**老师登记观察证据**，
按社区动作规范判断某个学生能否进入某场工作坊，并管理入课码、签到与事后重核。

```
python3 -m pip install -e '.[test]'
python3 -m pytest
uvicorn app.main:app --reload      # http://127.0.0.1:8000/docs
```

数据库默认 `data/workshop.sqlite3`（首次启动自动建表）。`app.main:create_app(db_path)` 可以指定路径。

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

## 目录

```
app/db.py          SQLite schema 与建模说明
app/service.py     领域逻辑：规范解析、求解调用、签发/签到/重核/勘误
app/solver.py      证据分配求解器与失败诊断（纯函数，可单测）
app/main.py        FastAPI 路由与错误映射
app/timeutil.py    统一 UTC 定宽时间字符串（文本序 = 时间序）
tests/             门槛求解、入课码流程、并发、API 契约
```
