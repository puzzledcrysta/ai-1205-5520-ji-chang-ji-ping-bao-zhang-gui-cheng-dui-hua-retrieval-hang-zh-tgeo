# 架构与核心设计 · airport_atc_rag · 机场机坪保障规程对话检索与航站区权限失效系统

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：机坪多轮机位/跑道指代消解、航站区 BLOCK-First 前置隔离、NOTAM 整数 UTC 秒半开 TTL 窗口过滤、BM25++CRC32 向量 RRF 融合与单趟在线 Softmax、NFKC 多字节字符偏移校验与温度校准 OOD 暂缓放行、SQLite WAL 乐观锁规则注册表与跨模块 `policy_hash` 缓存失效。
- **业务场景**：机场机坪调度员在航班推出、低能见度运行及慢车除冰保障时点检索生效航行通告，阻断国内地服人员越权访问国际区/塔台跑道通告并杜绝引用已取消或过期 NOTAM。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `apron_intent_core` | 多轮机位/滑行道/跑道指代消解与特情识别 | `src/airport_atc_rag/apron_intent_core/contracts.py` `src/airport_atc_rag/apron_intent_core/stand_resolver.py` `src/airport_atc_rag/apron_intent_core/service.py` | `tests/test_apron_intent_core.py` |
| `ramp_scope_acl` | 航站区与空侧分区 BLOCK-First 隔离门禁 | `src/airport_atc_rag/ramp_scope_acl/contracts.py` `src/airport_atc_rag/ramp_scope_acl/terminal_policy.py` `src/airport_atc_rag/ramp_scope_acl/service.py` | `tests/test_ramp_scope_acl.py` |
| `notam_ttl_engine` | 临时 NOTAM 整数 UTC 半开 TTL 窗口过滤 | `src/airport_atc_rag/notam_ttl_engine/contracts.py` `src/airport_atc_rag/notam_ttl_engine/ttl_evaluator.py` `src/airport_atc_rag/notam_ttl_engine/service.py` | `tests/test_notam_ttl_engine.py` |
| `apron_bm25_vec` | BM25++CRC32 向量 RRF 融合与在线 Softmax | `src/airport_atc_rag/apron_bm25_vec/contracts.py` `src/airport_atc_rag/apron_bm25_vec/fusion_scorer.py` `src/airport_atc_rag/apron_bm25_vec/service.py` | `tests/test_apron_bm25_vec.py` |
| `runway_span_verify` | NFKC 字符偏移溯源与温度校准 OOD 暂缓门控 | `src/airport_atc_rag/runway_span_verify/contracts.py` `src/airport_atc_rag/runway_span_verify/icao_grounder.py` `src/airport_atc_rag/runway_span_verify/service.py` | `tests/test_runway_span_verify.py` |
| `airport_rule_registry` | SQLite WAL 乐观锁规则注册表与原子清单 | `src/airport_atc_rag/airport_rule_registry/contracts.py` `src/airport_atc_rag/airport_rule_registry/registry_db.py` `src/airport_atc_rag/airport_rule_registry/service.py` | `tests/test_airport_rule_registry.py` |
| `apron_rag_receipt` | 机坪保障处置答复单合成与 WAL 归档 | `src/airport_atc_rag/apron_rag_receipt/contracts.py` `src/airport_atc_rag/apron_rag_receipt/receipt_archive.py` `src/airport_atc_rag/apron_rag_receipt/service.py` | `tests/test_apron_rag_receipt.py` |
| `dispatch_lifecycle` | 出单后旧单进展生命周期、回滚裁定与续行放行闸门 | `src/airport_atc_rag/dispatch_lifecycle/contracts.py` `src/airport_atc_rag/dispatch_lifecycle/order_archive.py` `src/airport_atc_rag/dispatch_lifecycle/service.py` | `tests/test_dispatch_governance.py` |
| `ramp_scope_acl/authorization` | 调度与通行预检共用的身份归一化与签批临时授权闸门 | `src/airport_atc_rag/ramp_scope_acl/authorization.py` | `tests/test_dispatch_governance.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | `ramp_scope_acl`：临时 GRANT 与航站区 BLOCK 规则同时命中地服岗位：采用 `BLOCK > GRANT > DEFAULT_TERMINAL_ISOLATED` 严格优先级并记录被压制规则 | `src/airport_atc_rag/ramp_scope_acl/terminal_policy.py:35` | `tests/test_ramp_scope_acl.py::TestRampScopeAcl::test_block_overrides_grant_regardless_of_rule_order` |
| INV-02 | `notam_ttl_engine`：`+08:00` 与 `Z` 混用且同设施多份 ACTIVE NOTAM 时段重叠：统一转为整数 UTC 纪元秒按 `[activate, expire)` 半开过滤，检出重叠并按最高序号裁决 | `src/airport_atc_rag/notam_ttl_engine/ttl_evaluator.py:95` | `tests/test_notam_ttl_engine.py::TestNotamTtlEngine::test_half_open_utc_ttl_boundary_and_timezone_normalization` |
| INV-03 | `airport_rule_registry`：多调度席并发取消 NOTAM 或修改航站区权限：在 WAL 排他事务内校核 `expected_epoch`，陈旧提交抛出 `EpochLockConflict` | `src/airport_atc_rag/airport_rule_registry/registry_db.py:146` | `tests/test_airport_rule_registry.py::TestAirportRuleRegistry::test_optimistic_lock_blocks_stale_epoch_commit` |
| INV-04 | `apron_bm25_vec`：极端放大融合 Logits（如 `±550`）输入 Softmax：采用单趟在线重缩放 `online_softmax_pass`，相对 60 位 `Decimal` 误差 `<1e-9` | `src/airport_atc_rag/apron_bm25_vec/fusion_scorer.py:30` | `tests/test_apron_bm25_vec.py::TestApronBm25Vec::test_online_softmax_stability_against_decimal_reference` |
| INV-05 | `runway_span_verify`：航站楼咖啡厅积分等非机坪域外提问仍返回高置信通告：温度缩放降低 ECE 后结合词汇重叠度与支撑概率下限触发 `HOLD_DISPATCH_OOD` | `src/airport_atc_rag/runway_span_verify/icao_grounder.py:133` | `tests/test_runway_span_verify.py::TestRunwaySpanVerify::test_ood_query_holds_dispatch_with_zero_spans` |
| INV-06 | `runway_span_verify`：含 `℃`、`㎡`、全角数字及跑道符号的通告经 NFKC 归一后切片偏移：建立 NFKC 折叠字符到原始 `[raw_lo, raw_hi)` 的逐码点对齐映射保证切片逐字吻合 | `src/airport_atc_rag/runway_span_verify/icao_grounder.py:13` | `tests/test_runway_span_verify.py::TestRunwaySpanVerify::test_nfkc_cjk_icao_symbol_offset_fidelity` |
| INV-07 | `apron_bm25_vec`：BM25+ 与 CRC32 余弦通道量纲差异巨大且前端位置曝光失衡：采用尺度无关 RRF 秩融合与 IPS 曝光折扣纠偏，通道整体缩放 2000 倍排序不变 | `src/airport_atc_rag/apron_bm25_vec/fusion_scorer.py:131` | `tests/test_apron_bm25_vec.py::TestApronBm25Vec::test_rrf_rank_fusion_invariant_to_score_scaling` |
| INV-08 | `ramp_scope_acl`：规则注册表取消 NOTAM 或旋转航站区策略后旧缓存未失效：`airport_rule_registry` 推送新 `policy_hash` 同步清空航站区 ACL、TTL 引擎与检索排序缓存 | `src/airport_atc_rag/ramp_scope_acl/service.py:23` | `tests/test_ramp_scope_acl.py::TestRampScopeAcl::test_policy_hash_rotation_invalidates_acl_cache` |
| INV-09 | 调度入口与通行预检入口必须同口径：两条入口都经 `build_operator_credential` + `decide_terminal_zone` 同一裁决核；`/api/apron/acl` 与 `/api/apron/precheck` 接受同构 `adhoc_acl` | `src/airport_atc_rag/ramp_scope_acl/authorization.py` `src/airport_atc_rag/__init__.py:precheck_passage` | `tests/test_dispatch_governance.py::TestPrecheckAndDispatchSameCaliber` |
| INV-10 | 无签批/过期临时 GRANT 不得放宽 `TOWER-OPS`（塔台运行区）与 `FUEL-FARM`（航油区）默认隔离：闸门扣留授权并审计，裁决回落默认隔离或显式 BLOCK；已签批授权仍受 BLOCK-First 压制 | `src/airport_atc_rag/ramp_scope_acl/authorization.py:_signoff_valid` | `tests/test_dispatch_governance.py::TestSignedTemporaryAuthorizationGate` |
| INV-11 | 提交/回滚并发时调度不等待规则提交（不调用 commit），管线钉扎只读快照并在出单前按当前活动版本乐观重对账；晚到旧 commit/rollback 被 `expected_epoch`（及可选 `base_policy_hash`）栅栏拒绝，台账不回退 | `src/airport_atc_rag/__init__.py:handle_dispatch` `src/airport_atc_rag/airport_rule_registry/registry_db.py:apply_registry_mutation` | `tests/test_dispatch_governance.py::TestVersionPinningAndLateOldWrites` |
| INV-12 | 出单后回滚按处置进展裁定旧单：`EXECUTED` 记录原样保留为 `HISTORICAL_PRESERVED`；未执行且范围含被收回分区/失效依据的订单转 `HALTED`/`BLOCKED_AFTER_ROLLBACK`，续行闸门 `continue_order` 按当前版本拒绝继续放行；不受影响订单 `CONTINUABLE` | `src/airport_atc_rag/__init__.py:adjudicate_rotation` `src/airport_atc_rag/dispatch_lifecycle/service.py` | `tests/test_dispatch_governance.py::TestRollbackAdjudicatesOrdersByProgress` |
