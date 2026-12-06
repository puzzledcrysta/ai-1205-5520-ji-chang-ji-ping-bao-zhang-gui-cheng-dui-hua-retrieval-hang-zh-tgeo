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
- `GET /api/apron/receipts`：机坪保障处置答复单归档流水
- `POST /api/apron/intent`：多轮机位/滑行道/跑道指代消解
- `POST /api/apron/acl`：航站区 BLOCK-First 权限裁决
- `POST /api/apron/notams/active`：指定保障时点的生效 NOTAM 清单
- `POST /api/apron/dispatch`：全链路航站区隔离检索与处置核验
- `POST /api/apron/registry/commit`：基于乐观锁的 NOTAM 撤销或航站区权限变更提交
