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
| `POST` | `/api/sessions/ask` | 执行单轮或多轮续问检索、失效重检与依据单生成 |
| `GET` | `/api/sessions/{session_id}/audit` | 校验会话全部历史依据单是否仍为现行有效 |
| `POST` | `/api/journal/export` | 原子导出台账 JSON 快照并返回 SHA-256 摘要 |

## 4. 配置说明

- `configs/retrieval_policy.json`：定义 BM25 参数、RRF 常数 `rrf_k`、三路融合权重、IPS 裁剪下限、温度缩放参数与 OOD 拒识门限。
- `configs/substation_catalog.json`：定义密级等级映射、变电站基础目录与冲突决胜默认策略。
