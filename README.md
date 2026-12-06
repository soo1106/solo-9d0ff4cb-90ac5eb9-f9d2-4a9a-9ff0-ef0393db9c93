# 本地备份块池 · 块卷 API

多台虚拟机共用一个**固定上限**的备份块池。某个卷临时写多了，也必须给其他卷
留足承诺（保底）空间。本服务用 FastAPI + SQLite 提供本地块卷 API。

## 核心规则与不变量

- 块池容量上限（块数）在启动时由环境变量固定，运行期不提供修改接口。
- 每块大小固定（字节），写入/覆盖的载荷必须恰好等长，否则 400 拒绝。
- 每个卷有值班员可调的**保底块数** `guarantee`。
- 卷的承诺量 = `max(已占用块数, 保底块数)`。全池不变量（任何时刻成立）：

  ```
  Σ max(volume.used, volume.guarantee) <= 池上限
  ```

  等价表述：**已占用块总数 + 各卷尚未使用的保底块合计 ≤ 池上限**。

- 批量写块：
  - **覆盖已有下标不另占块**（只替换数据）；
  - 同批 `releases` 释放的块**可抵扣**同批新增占用，按批后净值核对；
  - 核对基于拿到写锁那一刻的**实际用量**；不够则整批 `409` 退回，
    原块数据与保底保持不变；成功则整批一次可见。
- 保底调整（单卷或批量）同样在事务内按实际用量核对，任一子项失败整批不生效。

## 并发与原子性怎么保证

- SQLite 开 WAL；每个请求一条连接；所有写事务以 `BEGIN IMMEDIATE` 开始，
  立即拿 RESERVED 写锁，写事务在数据库层面被串行化。
- "读实际用量 → 算批后高水位 → 核对不变量 → 落库 → COMMIT" 在同一事务内完成，
  两个并发请求不可能同时通过容量核对。
- 任何异常一律 `ROLLBACK`；锁等待超时返回 `503 pool_busy`（请求未生效，可重试）。

## 启动（Docker Compose）

```bash
docker compose up --build
# 打开交互文档
open http://localhost:8000/docs      # 本机浏览器
```

可调环境变量（见 `docker-compose.yml`）：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `BLOCKPOOL_CAPACITY` | 64 | 块池上限（块数），启动后固定 |
| `BLOCK_SIZE` | 16 | 单块固定字节数（演示取小值） |
| `BLOCKPOOL_DB_PATH` | /data/blockpool.db | SQLite 文件位置（挂命名卷持久化） |

不用 Docker 时：

```bash
pip install -r requirements.txt
BLOCKPOOL_CAPACITY=64 BLOCK_SIZE=16 BLOCKPOOL_DB_PATH=./data/bp.db \
    uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API 一览（/docs 可直接试）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/pool` | 池状态：上限、已占用、未用保底、承诺量、余量、各卷用量 |
| POST | `/volumes` | 建卷 `{name, guarantee}`，建后即超上限则 409 |
| GET | `/volumes` | 列卷 |
| DELETE | `/volumes/{name}` | 删卷（块随外键级联释放） |
| PUT | `/volumes/{name}/guarantee` | 单卷保底调整（绝对值） |
| POST | `/volumes/guarantees:batch` | 批量保底调整，整批原子 |
| GET | `/volumes/{name}/blocks/{index}` | 读单块（Base64 返回） |
| POST | `/volumes/{name}/blocks:batch` | 批量写/释放，整批原子 |

批量块请求体：

```json
{
  "writes":   [{"index": 0, "data": "<base64，解码后恰好 BLOCK_SIZE 字节>"}],
  "releases": [{"index": 3}]
}
```

返回区分 `new_blocks`（净新增占用）、`overwrites`（覆盖不占块）、
`releases_applied`、`used_blocks_after`。

错误体统一为：

```json
{"error": {"code": "pool_invariant_violated", "message": "...", "details": {...}}}
```

常见码：`400 bad_request`（等长/下标/同批冲突等请求问题）、
`404 not_found`、`409 pool_invariant_violated`（容量/保底不变量，已回滚）、
`503 pool_busy`（锁繁忙，未生效可重试）。

## 实测

```bash
# 自起本地 uvicorn 子进程跑 44 项端到端断言（功能 + 争抢 + 整批退回）
python3 tests/e2e_test.py
# 对已运行的服务（含 compose 起的）跑：
BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_test.py
# 16 线程争抢 8 块余量的高压压测
python3 tests/stress_test.py
```

详见 [TEST_REPORT.md](./TEST_REPORT.md)。

## 目录

```
app/            FastAPI 应用（config/db/errors/schemas/service/main）
tests/          e2e_test.py（44 项断言）、stress_test.py（并发压测）
Dockerfile / docker-compose.yml / requirements.txt
```

## 已知余项

- 无鉴权/多租户隔离，定位为本地值班接口；如需暴露到网络应前置网关鉴权。
- 块数据以 Base64 over JSON 传输，适合小规模备份控制面；超大块吞吐场景应换二进制协议。
- 单实例 + 单 SQLite 文件；多实例共享存储不在设计范围内（SQLite 写锁为文件级）。
- 池上限/块大小为启动期配置，变更需重建或迁移库。
