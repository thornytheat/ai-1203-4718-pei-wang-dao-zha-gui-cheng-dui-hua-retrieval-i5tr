# 系统规格说明书（SPEC）

## 1. 业务目标与运行约束

本系统服务于供电所配网运行值班员在倒闸操作前的多轮规程核查场景，确保每条操作依据均满足以下四项硬性约束：

1. **先鉴权后检索**：仅在操作员于目标变电站享有对应操作类别与密级授权的条款集合中执行召回与打分。
2. **仅引用现行版本**：条款必须处于 `ACTIVE` 状态且查询时刻落在左闭右开 `[effective_from, effective_to)` 有效时间窗内。
3. **变更即刻失效重检**：规程升版/作废、权限撤销或检索配置变更时，自动识别并失效历史会话中的旧引用，并触发重新检索。
4. **可审计可复核**：每轮问答记录写入 SQLite WAL 台账，绑定 `acl_generation`、`index_generation`、`config_hash` 与逐句原文锚点，支持原子 JSON 快照导出。

## 2. 数据契约与状态机

### 2.1 权限规则（`AclRule`）
- 关键字段：`rule_id`, `operator_id`, `role`, `substation_id`, `region`, `max_clearance`, `allowed_categories`, `effect` (`ALLOW`/`DENY`), `priority` (`0..1000`), `version` (乐观锁版本号), `active`。
- 裁决排序键：`(-priority, -specificity_score, 0 if DENY else 1, rule_id)`，保证结果与规则存储顺序完全无关。

### 2.2 规程版本（`ProcedureVersion`）
- 状态集合：`ACTIVE`、`SUPERSEDED`、`REVOKED`、`OVERLAP_CONFLICT`。
- 时间窗语义：`effective_from <= as_of < effective_to`（`effective_to` 为 `null` 表示无限期有效）。
- 升版事务：在单个 SQLite 事务内校验旧版本 `lock_revision`，将旧版本置为 `SUPERSEDED` 并截断 `effective_to` 为新版本 `effective_from`，插入新版本条款并递增 `index_generation`。

### 2.3 检索与拒识状态码
- 召回状态：`OK`、`NO_AUTHORIZED_CORPUS`、`EMPTY_HIT`。
- 评估状态：`OK`、`PARTIAL_EMPTY_POSITIVE`、`ZERO_POSITIVE_EVAL`、`EMPTY_EVAL_BATCH`。
- 回答状态：`ANSWERED`、`ABSTAIN_UNAUTHORIZED`、`ABSTAIN_NO_EVIDENCE`、`ABSTAIN_LOW_CONFIDENCE`、`REJECT_OOD`。

## 3. HTTP API 接口清单

| 方法 | 路径 | 功能说明 |
|---|---|---|
| `GET` | `/healthz` | 返回服务状态、代码版本、配置哈希与最新 ACL/规程世代 |
| `GET` | `/routes` | 返回全部已注册 HTTP API 端点清单 |
| `GET` | `/api/acl/rules` | 查询变电站权限规则列表 |
| `POST` | `/api/acl/rules` | 创建权限规则或携带 `expected_version` 执行乐观锁更新（冲突返回 `409`） |
| `POST` | `/api/acl/evaluate` | 执行变电站权限裁决并输出冲突报告 |
| `GET` | `/api/procedures` | 查询配网倒闸规程版本及条款 |
| `POST` | `/api/procedures` | 登记新规程版本并执行时间窗重叠检查（重叠严格模式返回 `409`） |
| `POST` | `/api/procedures/supersede` | 原子升版规程并作废旧版本 |
| `POST` | `/api/sessions/ask` | 执行单轮或多轮续问检索、失效重检与依据单生成（携带纠错屏障，发出前比对世代） |
| `GET` | `/api/sessions/{session_id}/audit` | 校验会话全部历史依据单是否仍为现行有效 |
| `GET` | `/api/sessions/{session_id}/corrections` | 查询会话设备纠错事件、设备确认、引证作废覆盖与残存评估视图 |
| `GET` | `/api/sessions/{session_id}/salvage` | 评估历史各答复中仍可用于后续追问的逐句残存内容与量化比例 |
| `POST` | `/api/sessions/{session_id}/device-confirmations` | 登记值班员已核对确认的设备（同会话同标签幂等） |
| `POST` | `/api/sessions/{session_id}/device-corrections` | 纠正某轮认错设备（`old_device_tag -> new_device_tag`），作废旧指代引证并返回影响面与残存报告；支持 `expected_generation` 乐观屏障（冲突 `409`） |
| `POST` | `/api/sessions/{session_id}/voids/recheck` | 对纠错作废引证逐条重检版本/时间窗/授权/配置，更新恢复或隔离状态 |
| `POST` | `/api/device-corrections/{correction_id}/undo` | 撤销纠错、恢复原指代映射，并自动重检该纠错名下全部作废引证 |
| `POST` | `/api/journal/export` | 原子导出台账 JSON 快照并返回 SHA-256 摘要 |

## 4. 配置说明

- `configs/retrieval_policy.json`：定义 BM25 参数、RRF 常数 `rrf_k`、三路融合权重、IPS 裁剪下限、温度缩放参数与 OOD 拒识门限。
- `configs/substation_catalog.json`：定义密级等级映射、变电站基础目录与冲突决胜默认策略。

## 5. 设备指代纠错与引证作废语义（M8）

### 5.1 事件与屏障

- 纠错事件 `DeviceCorrection` 以 `(session_id, target_turn_no)` 为作用域，记录 `old_device_tag`（被认错设备）、`new_device_tag`（值班员改正后的设备）、可选原文表面文本与原因；状态机为 `APPLIED -> UNDONE`（撤销不可逆，重新纠正产生新事件）。
- 每个会话维护单调递增的 `device_reference_barrier.generation`：每次纠错生效与每次撤销都推进世代。追问在准备阶段快照 `observed_generation`，在台账追加（答复发出）前于会话级可重入锁内重读；世代不一致则按最新 `ReferenceState`（含沿纠错链的标签映射与环保护）整轮重新消解、召回、合成，保证**纠错生效后才发出的答复不使用旧指代**。
- 纠错提交与答复发出临界区使用同一会话锁串行化；两阶段 API 为 `GridDispatchRagPipeline.begin_turn(...)` / `emit_turn(pending)`，`ask_turn` 是二者的便捷组合。

### 5.2 引证作废与台账保全

- 纠错生效时扫描会话全部台账答复的每个锚点，设备依赖集合 = 条款 `equipment_tags` ∪ 证据原文实体抽取标签；凡依赖包含当前被撤 `old_device_tag` 的锚点，写入 `CitationVoidRecord`（状态 `VOID`，作废码 `DEVICE_REFERENCE_CORRECTED`）。
- 作废是独立覆盖层：`switch_rag_journal` 的原答复文本、原引证 JSON、行顺序与行数**永不因纠错而删除或改写**；纠错前后台账 SHA-256 指纹必须一致，原子导出快照仍包含原答复。

### 5.3 撤销与重检

- 撤销把纠错置为 `UNDONE` 并推进屏障，当前映射恢复为旧标签；但作废引证不会自动复活：系统复用 M5 `StaleCitationReaper.inspect_historical_citations` 逐条重检条款状态、左闭右开时间窗、ACL 授权与配置哈希。
- 重检通过置 `RECHECK_PASSED`，该段重新进入可携带上下文；重检失败置 `RECHECK_FAILED`（如 `PROCEDURE_REVOKED`、`ACL_REVOKED`、`EFFECTIVE_WINDOW_EXPIRED`），即使映射已恢复也继续隔离。

### 5.4 混合依赖答复的残存评估

- `SessionSalvageReport` 对每条答复输出逐锚点 `SalvageSegment` 裁决：`USABLE` 或 `QUARANTINED`，隔离原因包括 `DEVICE_REFERENCE_CORRECTED`、`MIXED_CONFIRMED_AND_CORRECTED_DEVICE`（同时依赖已确认设备与被撤设备）、`CITATION_VOIDED_BY_CORRECTION`、`VOIDED_CITATION_RECHECK_FAILED`、`CLAUSE_NOT_CURRENT`。
- 量化指标包括可用段数占比 `usable_segment_ratio` 与按证据句字符长度加权的 `usable_char_ratio`；答复级判定为 `FULLY_USABLE` / `PARTIALLY_USABLE` / `FULLY_WITHDRAWN` / `NO_ANCHORS`，并给出 `reusable_text` 与 `reusable_clause_ids`。
- 后续追问通过 `project_history_records` / `build_projection` 获得按当前映射改写标签、仅含抢救可用条款的历史上下文；新合成答复还经 `gate_answer_against_reference` 末道闸门剔除依赖被撤设备的锚点（全部被剔除时显式转为 `ABSTAIN_NO_EVIDENCE`），确保撤掉的依据不会被重新带回。
- 演练数据与 CLI 入口：`sample_data/device_correction_cases.json` 与 `python3 -m grid_dispatch_rag demo-correction`。
