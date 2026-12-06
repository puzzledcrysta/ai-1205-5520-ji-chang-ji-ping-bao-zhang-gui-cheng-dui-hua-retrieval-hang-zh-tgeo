# 系统设计文档 · 机场机坪保障规程对话检索与航站区权限失效（`airport_atc_rag`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：机坪多轮机位/跑道指代消解、航站区 BLOCK-First 前置隔离、NOTAM 整数 UTC 秒半开 TTL 窗口过滤、BM25++CRC32 向量 RRF 融合与单趟在线 Softmax、NFKC 多字节字符偏移校验与温度校准 OOD 暂缓放行、SQLite WAL 乐观锁规则注册表与跨模块 `policy_hash` 缓存失效。
- 使用者与场景：机场机坪调度员在航班推出、低能见度运行及慢车除冰保障时点检索生效航行通告，阻断国内地服人员越权访问国际区/塔台跑道通告并杜绝引用已取消或过期 NOTAM。
- **业务对象与输出**：对象：机坪调度员保障处置追问与航行通告 NOTAM 分区权限版本链；结果：按保障时点锁定生效通告并严格航站区隔离的处置答复单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `apron_intent_core` | 多轮机位/滑行道/跑道指代消解与特情识别 | 模块门面 `service.py` | `src/airport_atc_rag/apron_intent_core/contracts.py` `src/airport_atc_rag/apron_intent_core/stand_resolver.py` `src/airport_atc_rag/apron_intent_core/service.py` | `tests/test_apron_intent_core.py` |
| `ramp_scope_acl` | 航站区与空侧分区 BLOCK-First 隔离门禁 | 模块门面 `service.py` | `src/airport_atc_rag/ramp_scope_acl/contracts.py` `src/airport_atc_rag/ramp_scope_acl/terminal_policy.py` `src/airport_atc_rag/ramp_scope_acl/service.py` | `tests/test_ramp_scope_acl.py` |
| `notam_ttl_engine` | 临时 NOTAM 整数 UTC 半开 TTL 窗口过滤 | 模块门面 `service.py` | `src/airport_atc_rag/notam_ttl_engine/contracts.py` `src/airport_atc_rag/notam_ttl_engine/ttl_evaluator.py` `src/airport_atc_rag/notam_ttl_engine/service.py` | `tests/test_notam_ttl_engine.py` |
| `apron_bm25_vec` | BM25++CRC32 向量 RRF 融合与在线 Softmax | 模块门面 `service.py` | `src/airport_atc_rag/apron_bm25_vec/contracts.py` `src/airport_atc_rag/apron_bm25_vec/fusion_scorer.py` `src/airport_atc_rag/apron_bm25_vec/service.py` | `tests/test_apron_bm25_vec.py` |
| `runway_span_verify` | NFKC 字符偏移溯源与温度校准 OOD 暂缓门控 | 模块门面 `service.py` | `src/airport_atc_rag/runway_span_verify/contracts.py` `src/airport_atc_rag/runway_span_verify/icao_grounder.py` `src/airport_atc_rag/runway_span_verify/service.py` | `tests/test_runway_span_verify.py` |
| `airport_rule_registry` | SQLite WAL 乐观锁规则注册表与原子清单 | 模块门面 `service.py` | `src/airport_atc_rag/airport_rule_registry/contracts.py` `src/airport_atc_rag/airport_rule_registry/registry_db.py` `src/airport_atc_rag/airport_rule_registry/service.py` | `tests/test_airport_rule_registry.py` |
| `apron_rag_receipt` | 机坪保障处置答复单合成与 WAL 归档 | 模块门面 `service.py` | `src/airport_atc_rag/apron_rag_receipt/contracts.py` `src/airport_atc_rag/apron_rag_receipt/receipt_archive.py` `src/airport_atc_rag/apron_rag_receipt/service.py` | `tests/test_apron_rag_receipt.py` |
| `dispatch_lifecycle` | 旧单处置进展、回滚裁定与续行放行闸门 | 模块门面 `service.py` | `src/airport_atc_rag/dispatch_lifecycle/contracts.py` `src/airport_atc_rag/dispatch_lifecycle/order_archive.py` `src/airport_atc_rag/dispatch_lifecycle/service.py` | `tests/test_dispatch_governance.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 (`ramp_scope_acl`) | 临时 GRANT 与航站区 BLOCK 规则同时命中地服岗位；常见误区：按策略列表顺序后写覆盖前写，调整顺序即放行越权区 | 采用 `BLOCK > GRANT > DEFAULT_TERMINAL_ISOLATED` 严格优先级并记录被压制规则 | `src/airport_atc_rag/ramp_scope_acl/terminal_policy.py:35` | `tests/test_ramp_scope_acl.py::TestRampScopeAcl::test_block_overrides_grant_regardless_of_rule_order` |
| 版本生效时间窗重叠控制 (`notam_ttl_engine`) | `+08:00` 与 `Z` 混用且同设施多份 ACTIVE NOTAM 时段重叠；常见误区：直接按字符串比较或闭区间包含截止秒，造成过期误放行 | 统一转为整数 UTC 纪元秒按 `[activate, expire)` 半开过滤，检出重叠并按最高序号裁决 | `src/airport_atc_rag/notam_ttl_engine/ttl_evaluator.py:95` | `tests/test_notam_ttl_engine.py::TestNotamTtlEngine::test_half_open_utc_ttl_boundary_and_timezone_normalization` |
| 并发更新乐观锁冲突拦截 (`airport_rule_registry`) | 多调度席并发取消 NOTAM 或修改航站区权限；常见误区：无条件覆盖写回导致已取消通告重新生效 | 在 WAL 排他事务内校核 `expected_epoch`，陈旧提交抛出 `EpochLockConflict` | `src/airport_atc_rag/airport_rule_registry/registry_db.py:146` | `tests/test_airport_rule_registry.py::TestAirportRuleRegistry::test_optimistic_lock_blocks_stale_epoch_commit` |
| 极端得分数值溢出稳定性 (`apron_bm25_vec`) | 极端放大融合 Logits（如 `±550`）输入 Softmax；常见误区：直接指数运算溢出崩溃或产生 `NaN` | 采用单趟在线重缩放 `online_softmax_pass`，相对 60 位 `Decimal` 误差 `<1e-9` | `src/airport_atc_rag/apron_bm25_vec/fusion_scorer.py:30` | `tests/test_apron_bm25_vec.py::TestApronBm25Vec::test_online_softmax_stability_against_decimal_reference` |
| 置信度校准与分布外拒识 (`runway_span_verify`) | 航站楼咖啡厅积分等非机坪域外提问仍返回高置信通告；常见误区：仅依赖未校准排序分放行导致无依据回复 | 温度缩放降低 ECE 后结合词汇重叠度与支撑概率下限触发 `HOLD_DISPATCH_OOD` | `src/airport_atc_rag/runway_span_verify/icao_grounder.py:133` | `tests/test_runway_span_verify.py::TestRunwaySpanVerify::test_ood_query_holds_dispatch_with_zero_spans` |
| 多字节混排与偏移映射保真 (`runway_span_verify`) | 含 `℃`、`㎡`、全角数字及跑道符号的通告经 NFKC 归一后切片偏移；常见误区：用展开串坐标直接切片原 `bulletins` 文本导致越界或漏字 | 建立 NFKC 折叠字符到原始 `[raw_lo, raw_hi)` 的逐码点对齐映射保证切片逐字吻合 | `src/airport_atc_rag/runway_span_verify/icao_grounder.py:13` | `tests/test_runway_span_verify.py::TestRunwaySpanVerify::test_nfkc_cjk_icao_symbol_offset_fidelity` |
| 多路异构分数融合与位置纠偏 (`apron_bm25_vec`) | BM25+ 与 CRC32 余弦通道量纲差异巨大且前端位置曝光失衡；常见误区：直接线性加权和造成单通道垄断 | 采用尺度无关 RRF 秩融合与 IPS 曝光折扣纠偏，通道整体缩放 2000 倍排序不变 | `src/airport_atc_rag/apron_bm25_vec/fusion_scorer.py:131` | `tests/test_apron_bm25_vec.py::TestApronBm25Vec::test_rrf_rank_fusion_invariant_to_score_scaling` |
| 版本与参数变更缓存自动失效 (`ramp_scope_acl`) | 规则注册表取消 NOTAM 或旋转航站区策略后旧缓存未失效；常见误区：缓存仅按设施和角色建键，忽略 `policy_hash` 变更 | `airport_rule_registry` 推送新 `policy_hash` 同步清空航站区 ACL、TTL 引擎与检索排序缓存 | `src/airport_atc_rag/ramp_scope_acl/service.py:23` | `tests/test_ramp_scope_acl.py::TestRampScopeAcl::test_policy_hash_rotation_invalidates_acl_cache` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
