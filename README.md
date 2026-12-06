> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# airport_atc_rag · 机场机坪保障规程对话检索与航站区权限失效系统

- **领域**：`AI/ML - 搜索与推荐`（对话检索 RAG 与文档权限/版本失效）
- **运行依赖**：Python 3.11 纯标准库零第三方依赖（`sqlite3` WAL、`http.server.ThreadingHTTPServer`、`argparse`、`dataclasses`、`zlib`、`unicodedata`）
- **核心业务目标**：面向机场机坪调度员的多轮保障追问，前置执行航站区 BLOCK-First 隔离裁剪与临时航行通告（NOTAM）整数 UTC 半开 TTL 窗口过滤，经 BM25+ 与 CRC32 稠密投影 RRF 融合、在线 Softmax 归一化、NFKC 字符偏移校验与温度校准 OOD 暂缓放行门控，生成可落盘追查的机坪调度处置答复单。

## 快速运行

```bash
# 1. 运行全量单元测试（纯标准库）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 2. 运行机坪保障多轮追问演示（输出 JSON）
PYTHONPATH=src python3 -m airport_atc_rag.cli demo

# 3. 运行航站区隔离/过期NOTAM/域外拒识退化演示（输出 JSON）
PYTHONPATH=src python3 -m airport_atc_rag.cli degraded

# 4. 启动 HTTP JSON 服务（默认 8000，Compose 映射 18520）
PYTHONPATH=src python3 -m airport_atc_rag.server --host 0.0.0.0 --port 8000
```

## HTTP API 路由

- `GET /healthz`：存活探针与当前 `epoch` / `policy_hash`
- `GET /routes`：接口清单
- `GET /api/apron/registry/log`：SQLite WAL 规则修订台账历史
- `POST /api/apron/registry/commit`：基于乐观锁的 NOTAM 撤销或航站区权限变更提交（支持 `base_policy_hash` 内容栅栏，晚到旧版本返回 409）
- `POST /api/apron/registry/rollback`：回滚活动指针到旧 epoch，并按处置进展裁定全部旧单（返回 `adjudication`）
- `GET /api/apron/receipts`：机坪保障处置答复单归档流水
- `GET /api/apron/orders`：处置单生命周期状态（`ISSUED/PRECHECKED/RELEASED/EXECUTED/HALTED`）
- `POST /api/apron/orders/advance`：推进旧单处置进展（如标记 `EXECUTED` 已执行）
- `POST /api/apron/orders/continue`：出单后续行/通行放行核验，按当前有效版本重裁分区与通告依据
- `POST /api/apron/orders/adjudicate`：按各单钉扎 epoch 与当前版本扫查裁定
- `POST /api/apron/intent`：多轮机位/滑行道/跑道指代消解
- `POST /api/apron/acl`：通行预检入口的航站区 BLOCK-First 权限裁决（接受与调度同构的 `adhoc_acl` 签批字段；携带 `messages` 时直接跑全链路检索并交付当前处置结果）
- `POST /api/apron/precheck`（别名 `/api/apron/passage/precheck`、`/api/apron/access/precheck`）：通行预检入口；仅 `zone` 时返回单区裁决，携带 `messages` 时执行与调度完全相同的检索链路
- `POST /api/apron/notams/active`：指定保障时点的生效 NOTAM 清单
- `POST /api/apron/dispatch`：调度入口，全链路航站区隔离检索与处置核验，出单前按当前活动版本做乐观重对账并归档、登记生命周期

### 签批临时授权与敏感分区隔离

`TOWER-OPS`（塔台运行区）与 `FUEL-FARM`（航油区）为默认隔离敏感分区（可由策略文件 `protected_zones` 配置，中文别名见 `zone_aliases`）。
临时 `GRANT`（`adhoc_acl`）只有携带有效签批（`signed:true` 或同时给出 `approved_by` 与 `approval_id`，可选 `valid_until_utc` 有效期）才会参与裁决；
无签批或过期的临时授权在预检与正式答复中一律被扣留并写入 `authorization_audit.rejected`，不能放宽这两个分区的默认权限隔离。
已签批授权仍受 `BLOCK > GRANT > DEFAULT_TERMINAL_ISOLATED` 优先级约束。

### 出单后回滚的旧单裁定

回滚（或权限收紧提交后的扫查）对每张已出单按其处置进展裁定：

- `EXECUTED`（已执行）：`HISTORICAL_PRESERVED`——归档回执、证据与 epoch 原样保留，不再触发放行；
- 未执行且处置范围包含被收回分区/失效依据：`BLOCKED_AFTER_ROLLBACK`，订单转 `HALTED` 留作历史，后续 `/orders/continue` 一律拒绝继续放行；
- 范围仍有效：`CONTINUABLE`，可按进展继续推进。

调度链路只读取活动快照、从不等待规则提交；若处理期间 epoch 轮换，会以新快照重跑并在出单时钉扎当前版本（回执 `version_trace` 记录 `start/final epoch` 与重试次数）。
