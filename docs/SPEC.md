# 规格与数据契约 · airport_atc_rag

## 1. 模块契约与有向无环依赖（DAG）

`AirportAtcRagSystem` 编排 7 个独立业务子包，兄弟子包之间仅经 `contracts.py` 与 `service.py` 衔接，无环依赖：

1. `apron_intent_core`：输入 `CoordinatorMessage` 序列，提取机位/滑行道/跑道 ICAO 编号并消解多轮指代，输出 `ResolvedApronIntent`。
2. `ramp_scope_acl`：按 `BLOCK > GRANT > DEFAULT_TERMINAL_ISOLATED` 优先级执行航站区隔离裁剪，输出 `RampIsolationOutput`。
3. `notam_ttl_engine`：将 `Z`/`+08:00` 时间解析为整数 UTC 纪元秒，按 `[activate_sec, expire_sec)` 半开窗口剔除 `EXPIRED`/`CANCELLED`/`PENDING` 通告并检测同设施重叠通告，输出 `NotamTtlBatchResult`。
4. `apron_bm25_vec`：运行 BM25+（`k1=1.5, b=0.75, delta=1.0`）与 40 维 CRC32 字符二元组稠密余弦通道，经尺度无关 RRF 融合与 IPS 曝光折扣，再由单趟在线 Softmax 输出 `ApronSearchOutput`。
5. `runway_span_verify`：构建 NFKC 小写展开串到原串 `[char_lo, char_hi)` 坐标映射，执行温度缩放校准（`T=1.3`）与 OOD 暂缓放行判断，输出 `RunwaySpanVerdict`。
6. `airport_rule_registry`：通过 `ApronSqliteStore` 在 WAL 模式下维护 `rule_revisions` 与 `rule_active_ptr`，以 `expected_epoch` 乐观锁提交变更、计算 `policy_hash` 并原子落盘清单，同时广播失效下游缓存。
7. `apron_rag_receipt`：汇总全链路证据生成 `ApronDispatchReceipt`，归档至 `apron_dispatch_receipts`。

## 2. 核心算法与数值保证

- **单趟在线 Softmax**：单轮遍历维护全局最大值 `m_curr` 与重缩放分母 `d_curr`，在 `±550` 极端 Logits 下零溢出且相对 60 位 `Decimal` 基线误差 `< 1e-9`。
- **RRF 排序尺度不变性**：仅依赖通道离散名次 `rank_lex` 与 `rank_vec`，单通道分值放大千倍不改变融合排序。
- **校准与暂缓门限**：温度缩放降低预期校准误差（ECE），词汇重叠度或校准置信度低于下限时触发 `HOLD_DISPATCH_OOD` 或 `HOLD_DISPATCH_LOW_EVIDENCE`。

## 3. 隔离与暂缓原因码

- `BLOCK_OVERRIDES_GRANT` / `EXPLICIT_ZONE_BLOCK` / `BADGE_LEVEL_INSUFFICIENT`：航站区越权隔离。
- `NOTAM_EXPIRED` / `NOTAM_CANCELLED` / `TTL_EXPIRED` / `TTL_NOT_YET_ACTIVE`：失效或超出半开保障窗的航行通告。
- `HOLD_DISPATCH_OOD` / `HOLD_DISPATCH_LOW_EVIDENCE` / `HOLD_NO_NOTAMS`：域外或低证据暂缓放行。
