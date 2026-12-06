# 实测报告

环境：Linux 6.8 / Python 3.11 / FastAPI 0.165.2 / uvicorn 0.55.0 / SQLite（标准库 sqlite3）。
本沙箱无 Docker 守护进程，Docker 构建未在本机执行；容器交付物（`Dockerfile`、
`docker-compose.yml`）已备妥并通过 YAML 语法校验，实测以 uvicorn 本地进程进行，
容器内为同一套应用代码，可用 `BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_test.py` 复测。

## 一、做成的功能

1. 固定上限块池：`BLOCKPOOL_CAPACITY` 启动期固定；`BLOCK_SIZE` 固定块字节数，非等长载荷 400 拒绝。
2. 卷管理：建卷（带保底，建后即超上限则 409 且不落库）、列卷、删卷（块级联释放）。
3. 保底调整：单卷 `PUT /volumes/{name}/guarantee` 与批量 `POST /volumes/guarantees:batch`，
   均按实际用量核对 `Σ max(used, guarantee) <= cap`，失败整批退回、保底保持原值。
4. 块读：`GET /volumes/{name}/blocks/{index}`，Base64 返回；卷/块不存在分别 404。
5. 批量写/释放（等长块）：
   - 覆盖已有下标只换数据、不新增占用（响应分别统计 `new_blocks` / `overwrites`）；
   - 同批释放可抵扣同批新增，按批后净值核对容量；
   - 释放未占用块、同下标既写又释等请求 400；
   - 容量不足 409，整批 ROLLBACK，成功才整批可见。
6. 并发安全：WAL + 每请求连接 + `BEGIN IMMEDIATE` 写锁串行化，核对与生效同一事务；
   锁忙返回 503（未生效，可重试）。
7. 池状态视图 `GET /pool`：上限、已占用、未用保底合计、承诺量、余量、各卷高水位。
8. Docker Compose 一键启动，命名卷持久化 SQLite，`/docs`（Swagger UI）可直接演示，含健康检查。

## 二、实测结果

### 1. 端到端功能/争抢/退回（`tests/e2e_test.py`，cap=10、块=16B）

连续 3 轮结果均为 **44 项 PASS / 0 FAIL**。覆盖分组：

| 分组 | 代表断言 | 结果 |
| --- | --- | --- |
| 建卷与保底 | 超上限建卷 409 且卷不存在；初始承诺=保底和、余量=3 | PASS |
| 等长块校验 | 短载荷 400，事务不开启 | PASS |
| 批量写与覆盖 | 写 5 块 new=5；再覆盖 2 块 new=0、overwrites=2、占用仍 5；读回新内容 | PASS |
| 释放抵扣新增 | 新写 3 + 释放 2 的混合批成功，批后占用 6，被释块 404 | PASS |
| 整批退回 | 超余量混合批 409；退回前后 `/pool` 逐字段相等；计划释放的块仍在、计划新写的块不存在 | PASS |
| 保底调整 | 打满后再上调 409 且原值不变；含不存在卷的批量调整整批 404、合法项也不部分生效；容量型批量调整 409 整批退回 | PASS |
| 并发争抢余量 | 池留 1 块余量，两线程屏障后同时各抢 1 块：**恰好 1 个 200、1 个 409**，负方未占块，争抢后池恰好打满 | PASS |
| 终态不变量 | `Σ max(used,guarantee) == committed(10) <= cap(10)` | PASS |

一轮典型终态：

```json
{"capacity_blocks": 10, "used_blocks": 10, "reserved_unused_blocks": 0,
 "committed_blocks": 10, "free_blocks": 0,
 "volumes": [{"name": "vol-a-...", "guarantee": 0, "used_blocks": 4},
             {"name": "vol-b-...", "guarantee": 0, "used_blocks": 6}]}
```

### 2. 高压争抢压测（`tests/stress_test.py`，cap=40、余量 8、16 线程并发各抢 1 块）

连续 2 轮，结果确定性一致：

```
线程数=16 余量=8
成功=8 被409拒绝=8 其他=0
压测卷实际占用=8 池承诺=40/40 free=0
  [PASS] 成功数恰好等于余量
  [PASS] 其余全部 409
  [PASS] 压测卷占用等于成功数
  [PASS] 不变量未突破
```

无 503、无超发，说明写锁串行化在高并发下严格守住余量。

### 3. /docs 与手工请求

- `GET /docs` → 200（Swagger UI）；`/openapi.json` 列出全部 9 条路由。
- 手工建卷（保底 10）→ 写 1 块 → `/pool` 显示 `used=1, reserved_unused=9, committed=10, free=54`，账实相符。

## 三、复测方式

```bash
# 本地（依赖 fastapi/uvicorn/requests）
python3 tests/e2e_test.py
python3 tests/stress_test.py

# Docker Compose 起服务后打活实例
docker compose up --build -d
BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_test.py
```

## 四、余项（未做/有意不做）

1. 沙箱无 Docker 守护进程，未实际执行 `docker compose build/up`；配置已过 YAML 校验，
   需在有 Docker 的环境跑一次冒烟（健康检查与 `/docs`）。
2. 无鉴权与配额分租户，定位本地值班接口；跨网络暴露需前置网关。
3. Base64+JSON 面向控制面小数据面；大块高吞吐应换二进制/分块协议。
4. 单实例单文件 SQLite，不支持多实例共享同一数据目录；上限/块大小变更需迁移。
5. 未做分页与卷级块列表枚举（当前按需按 index 读），如需要可再加 `GET /volumes/{name}/blocks`。
