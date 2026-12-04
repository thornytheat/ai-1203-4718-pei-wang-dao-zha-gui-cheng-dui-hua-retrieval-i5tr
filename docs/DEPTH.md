# 深度设计与验收映射（DEPTH）

- **领域 / 标准子方向**：`AI/ML - 搜索与推荐`
- **核心业务环节**：对话检索 RAG 与文档权限-版本失效
- **运行基线**：Python 3.11 纯标准库（零第三方依赖），SQLite WAL 持久化 + 原子 JSON 快照导出 + `ThreadingHTTPServer` HTTP API

## 功能模块

| 模块编号 | 业务子包 | 核心职责 | 核心代码文件 | 对应单元测试 |
|---|---|---|---|---|
| M1 | `substation_acl_store` | 变电站分级权限矩阵 SQLite WAL 存储、显式优先级顺序无关裁决与乐观锁防覆盖 | `src/grid_dispatch_rag/substation_acl_store/contracts.py`, `src/grid_dispatch_rag/substation_acl_store/service.py` | `tests/test_substation_acl_store.py` |
| M2 | `procedure_ver_index` | 配网倒闸规程修订版本库、左闭右开生效时间窗重叠检测与升版/作废世代递增 | `src/grid_dispatch_rag/procedure_ver_index/contracts.py`, `src/grid_dispatch_rag/procedure_ver_index/service.py` | `tests/test_procedure_ver_index.py` |
| M3 | `turn_context_resolver` | 多轮倒闸问答指代消解、查询改写与全半角/组合字符/Emoji 精确 Offset 对齐 | `src/grid_dispatch_rag/turn_context_resolver/contracts.py`, `src/grid_dispatch_rag/turn_context_resolver/service.py` | `tests/test_turn_context_resolver.py` |
| M4 | `scoped_clause_recall` | 前置 ACL 过滤后的三路异构召回、分位数/RRF 融合、IPS 纠偏与空正样本安全评估 | `src/grid_dispatch_rag/scoped_clause_recall/contracts.py`, `src/grid_dispatch_rag/scoped_clause_recall/service.py` | `tests/test_scoped_clause_recall.py` |
| M5 | `stale_citation_reaper` | 阶段计算图 DAG 环检测、配置与世代复合缓存失效、旧引用自动作废与触发重检 | `src/grid_dispatch_rag/stale_citation_reaper/contracts.py`, `src/grid_dispatch_rag/stale_citation_reaper/service.py` | `tests/test_stale_citation_reaper.py` |
| M6 | `grounded_answer_synth` | 基于现行授权条款的逐句证据锚点合成、温度缩放 ECE 校准与 OOD 拒识门控 | `src/grid_dispatch_rag/grounded_answer_synth/contracts.py`, `src/grid_dispatch_rag/grounded_answer_synth/service.py` | `tests/test_grounded_answer_synth.py` |
| M7 | `switch_rag_journal` | 绑定权限世代与规程世代的 SQLite WAL 问答审计台账、现行核验与原子 JSON 导出 | `src/grid_dispatch_rag/switch_rag_journal/contracts.py`, `src/grid_dispatch_rag/switch_rag_journal/service.py` | `tests/test_switch_rag_journal.py` |
| M8 | `device_correction` | 值班员设备认错纠正：会话内单调纠错屏障、旧指代引证作废覆盖（台账原答复只读保全）、并发追问发出前屏障比对重算、撤销纠错恢复指代并强制重检作废条款、逐锚点设备依赖的答复残存评估与后续追问上下文投影/证据闸门 | `src/grid_dispatch_rag/device_correction/contracts.py`, `src/grid_dispatch_rag/device_correction/service.py` | `tests/test_device_correction.py` |

## 模块依赖 DAG

- `substation_acl_store`（M1）、`procedure_ver_index`（M2）、`turn_context_resolver`（M3）无上游模块依赖。
- `scoped_clause_recall`（M4）仅依赖 M1、M2、M3 公开门面。
- `stale_citation_reaper`（M5）仅依赖 M1、M2、M4 公开门面。
- `grounded_answer_synth`（M6）仅依赖 M3、M4、M5 公开门面。
- `switch_rag_journal`（M7）仅依赖 M1、M2、M5、M6 公开门面。
- `device_correction`（M8）依赖 M2、M5（重检器，可缺省内置等价核查）、M7 台账与 M3 分词/解析契约；`pipeline` 把 M8 屏障嵌入 M3→M4→M5→M6→M7 编排的“准备-发出”两阶段临界区。

## 关键陷阱（TRAP）登记与测试映射

| 陷阱编号 | 业务风险场景 | 工程防护实现 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-19 | 多条变电站授权与禁止规则同时命中同一操作员与条款类别 | 显式 `priority` + 精确度 + `DENY` 优先确定性排序并输出完整 `AclConflictReport`，调整规则顺序结果不变 | `src/grid_dispatch_rag/substation_acl_store/service.py` | `tests/test_substation_acl_store.py::TestSubstationAclStore::test_trap19_rule_order_invariance_and_conflict_report` |
| TRAP-25 | 同规程编码的两个版本生效时间窗重叠导致取版不确定 | 显式采用左闭右开 `[effective_from, effective_to)` 区间检测交集，严格模式拦截并上报冲突区间，非严格模式标记 `OVERLAP_CONFLICT` | `src/grid_dispatch_rag/procedure_ver_index/service.py` | `tests/test_procedure_ver_index.py::TestProcedureVersionIndex::test_trap25_overlapping_effective_window_rejected_and_flagged` |
| TRAP-26 | 并发或陈旧提交覆盖最新权限规则或规程修订状态 | 权限规则 `version` 与规程 `lock_revision` 乐观锁条件更新，版本号不匹配时拒绝写入并抛出陈旧版本异常 | `src/grid_dispatch_rag/substation_acl_store/service.py`, `src/grid_dispatch_rag/procedure_ver_index/service.py` | `tests/test_substation_acl_store.py::TestSubstationAclStore::test_trap26_optimistic_lock_rejects_stale_update`, `tests/test_procedure_ver_index.py::TestProcedureVersionIndex::test_trap26_stale_lock_revision_blocks_revoke_and_supersede` |
| TRAP-43 | 全负样本桶、无权限空语料或空命中查询导致指标假高与除零崩溃 | 召回返回 `NO_AUTHORIZED_CORPUS`/`EMPTY_HIT`，评估器在空正样本下返回 `ZERO_POSITIVE_EVAL`/`PARTIAL_EMPTY_POSITIVE` 与 `empty_positive_count`，避免 `0/0` | `src/grid_dispatch_rag/scoped_clause_recall/service.py` | `tests/test_scoped_clause_recall.py::TestScopedClauseRecall::test_trap43_zero_positive_and_empty_hit_safe_semantics` |
| TRAP-44 | 未校准原始打分盲目放行与分布外 OOD 输入高置信误判 | 温度缩放置信度校准器拟合最优温度显著降低 ECE，结合语义/术语 OOD 能量距离触发显式 `REJECT_OOD` 拒识标记 | `src/grid_dispatch_rag/grounded_answer_synth/service.py` | `tests/test_grounded_answer_synth.py::TestGroundedAnswerSynth::test_trap44_temperature_scaling_reduces_ece`, `tests/test_grounded_answer_synth.py::TestGroundedAnswerSynth::test_trap44_ood_query_triggers_explicit_rejection` |
| TRAP-45 | 全半角、组合音标与 Emoji 混排文本归一化后字符 Offset 错位 | `OffsetPreservingTokenizer` 按字符簇维护规范化流到原文 `[start, end)` 精确映射，Token 与实体回切原文逐字吻合 | `src/grid_dispatch_rag/turn_context_resolver/service.py` | `tests/test_turn_context_resolver.py::TestTurnContextResolver::test_trap45_mixed_fullwidth_emoji_combining_offsets_exact` |
| TRAP-50 | BM25、语义余弦与结构分异构量纲直接相加以及曝光位置偏置 | 采用分位数归一化 + RRF 秩融合免疫单路尺度放大，并结合历史位次倾向执行 IPS 逆倾向加权纠偏提权尾部高质条款 | `src/grid_dispatch_rag/scoped_clause_recall/service.py` | `tests/test_scoped_clause_recall.py::TestScopedClauseRecall::test_trap50_channel_scale_invariance`, `tests/test_scoped_clause_recall.py::TestScopedClauseRecall::test_trap50_ips_debiasing_lifts_tail_high_quality_clause` |
| TRAP-54 | 多阶段特征/检索缓存环依赖与配置、权限或规程变更后陈旧复用 | `StageGraph` 三色 DFS 环检测拦截循环依赖；缓存键绑定代码版本、配置哈希、上游摘要与权限/规程世代，变更即作废重算 | `src/grid_dispatch_rag/stale_citation_reaper/service.py` | `tests/test_stale_citation_reaper.py::TestStaleCitationReaper::test_trap54_stage_graph_detects_cycle`, `tests/test_stale_citation_reaper.py::TestStaleCitationReaper::test_trap54_config_hash_change_invalidates_cache_and_recomputes` |
| TRAP-57 | 设备认错纠正后：旧指代引证被继续沿用、纠错误删台账原答复、并发追问在纠错生效后仍发出旧指代答复、撤销纠错盲目复活已失效条款、混合依赖答复把被撤依据带回后续追问 | 纠错事件带会话单调屏障世代（apply/undo 均推进）；作废只写 `citation_voids` 覆盖表，台账原行/原答复/原引证只读保全并以 SHA-256 指纹前后比对；追问采用 `begin_turn` 快照 + `emit_turn` 会话锁内屏障比对，世代前进即按新映射整轮重算并过设备依赖闸门；撤销只恢复映射，作废引证逐条交 M5 重检，`RECHECK_PASSED` 才恢复、`RECHECK_FAILED` 继续隔离；逐锚点设备依赖输出 `SessionSalvageReport` 段数/字符占比与可复用文本，历史投影只携带抢救可用条款 | `src/grid_dispatch_rag/device_correction/service.py`, `src/grid_dispatch_rag/pipeline.py` | `tests/test_device_correction.py::TestDeviceCorrectionService::test_correction_voids_old_reference_citations_but_never_deletes_ledger`, `tests/test_device_correction.py::TestDeviceCorrectionService::test_salvage_report_quantifies_partial_mixed_answer`, `tests/test_device_correction.py::TestDeviceCorrectionService::test_undo_recheck_failure_keeps_voided_evidence_quarantined`, `tests/test_device_correction.py::TestCorrectionScenarioPipelineAndApi::test_deterministic_race_begin_before_correction_emit_after`, `tests/test_device_correction.py::TestCorrectionScenarioPipelineAndApi::test_real_threads_concurrent_asks_and_correction_cycles` |
