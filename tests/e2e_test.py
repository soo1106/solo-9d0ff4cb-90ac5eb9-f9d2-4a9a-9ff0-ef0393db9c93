#!/usr/bin/env python3
"""端到端实测脚本：功能用例 + 并发争抢余量 + 整批退回验证。

用法：
  1) 自起本地进程（需 fastapi/uvicorn 可导入）：
       python3 -I tests/e2e_test.py
     可选环境变量 BLOCKPOOL_CAPACITY / BLOCK_SIZE / BLOCKPOOL_DB_PATH
  2) 打已运行的服务（如 docker compose 起的）：
       BASE_URL=http://127.0.0.1:8000 python3 -I tests/e2e_test.py

脚本只依赖标准库 + requests，不与被测代码共享模块。
"""
from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests

RUN_ID = f"t{int(time.time() * 1000)}"
BLOCK_SIZE = int(os.environ.get("BLOCK_SIZE", "16"))
CAPACITY = int(os.environ.get("BLOCKPOOL_CAPACITY", "10"))


def block(seed: int) -> str:
    raw = (f"blk-{seed}-" + "x" * BLOCK_SIZE)[:BLOCK_SIZE].encode()
    assert len(raw) == BLOCK_SIZE
    return base64.b64encode(raw).decode()


@dataclass
class Report:
    passed: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)

    def check(self, name: str, cond: bool, detail: str = "") -> None:
        if cond:
            self.passed.append(name)
            print(f"  [PASS] {name}")
        else:
            self.failed.append((name, detail))
            print(f"  [FAIL] {name} :: {detail}")

    def check_eq(self, name: str, got, want) -> None:
        self.check(name, got == want, f"got={got!r} want={want!r}")


def wait_ready(base_url: str, proc: subprocess.Popen | None, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    last_err = ""
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"服务进程提前退出 rc={proc.returncode}")
        try:
            r = requests.get(f"{base_url}/pool", timeout=2)
            if r.status_code == 200:
                return
        except requests.RequestException as exc:
            last_err = str(exc)
        time.sleep(0.3)
    raise RuntimeError(f"服务未就绪: {last_err}")


def main() -> int:
    base_url = os.environ.get("BASE_URL")
    proc = None
    tmpdir = None
    if not base_url:
        tmpdir = tempfile.mkdtemp(prefix="blockpool-e2e-")
        db_path = os.path.join(tmpdir, "test.db")
        env = os.environ.copy()
        env["BLOCKPOOL_DB_PATH"] = db_path
        env.setdefault("BLOCKPOOL_CAPACITY", str(CAPACITY))
        env.setdefault("BLOCK_SIZE", str(BLOCK_SIZE))
        # 自选空闲端口；从仓库根目录启动，保证 app 包可导入
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            actual_port = sock.getsockname()[1]
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # 依赖通过 PYTHONPATH 注入（沙箱内无 pip/venv），子进程同样继承
        extra_paths = [p for p in sys.path if p and os.path.isdir(p)]
        env["PYTHONPATH"] = os.pathsep.join(
            [repo_root] + [p for p in extra_paths if p != repo_root]
        )
        proc = subprocess.Popen(
            [
                sys.executable, "-P", "-m", "uvicorn",
                "app.main:app", "--host", "127.0.0.1", "--port", str(actual_port),
            ],
            cwd=repo_root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        base_url = f"http://127.0.0.1:{actual_port}"

    rep = Report()
    try:
        wait_ready(base_url, proc)
        run_tests(base_url, rep)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    print("\n================ 汇总 ================")
    print(f"通过 {len(rep.passed)} 项，失败 {len(rep.failed)} 项")
    for name, detail in rep.failed:
        print(f"  - {name}: {detail}")
    return 1 if rep.failed else 0


def run_tests(base: str, rep: Report) -> None:
    vol_a = f"vol-a-{RUN_ID}"
    vol_b = f"vol-b-{RUN_ID}"
    vol_c = f"vol-c-{RUN_ID}"
    cap = requests.get(f"{base}/pool").json()["capacity_blocks"]
    print(f"目标 {base}，池上限={cap} 块，块大小={BLOCK_SIZE} 字节\n")

    # ---------- 1. 建卷与保底 ----------
    r = requests.post(f"{base}/volumes", json={"name": vol_a, "guarantee": 4})
    rep.check("建卷A(保底4)", r.status_code == 201, r.text)
    r = requests.post(f"{base}/volumes", json={"name": vol_b, "guarantee": 3})
    rep.check("建卷B(保底3)", r.status_code == 201, r.text)

    # 保底总和不得超过上限：cap=10，已承诺 7，再要 5 必拒
    r = requests.post(f"{base}/volumes", json={"name": vol_c, "guarantee": cap})
    rep.check(
        "超上限建卷被 409 拒绝且无副作用",
        r.status_code == 409 and r.json()["error"]["code"] == "pool_invariant_violated",
        r.text,
    )
    r = requests.get(f"{base}/volumes")
    rep.check("被拒卷确实不存在", all(v["name"] != vol_c for v in r.json()), r.text)

    status = requests.get(f"{base}/pool").json()
    rep.check_eq("初始承诺=保底之和7", status["committed_blocks"], 7)
    rep.check_eq("初始已占用0", status["used_blocks"], 0)
    rep.check_eq("初始未用保底7", status["reserved_unused_blocks"], 7)
    rep.check_eq("初始余量3", status["free_blocks"], cap - 7)

    # ---------- 2. 非法块大小 ----------
    bad = base64.b64encode(b"short").decode()
    r = requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={"writes": [{"index": 0, "data": bad}], "releases": []},
    )
    rep.check("非等长块被 400 拒绝", r.status_code == 400, r.text)

    # ---------- 3. 批量写入、覆盖不占新块 ----------
    r = requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={
            "writes": [{"index": i, "data": block(100 + i)} for i in range(5)],
            "releases": [],
        },
    )
    rep.check("A 一次写 5 块成功", r.status_code == 200, r.text)
    body = r.json()
    rep.check_eq("其中新块5", body["new_blocks"], 5)
    rep.check_eq("写后占用5", body["used_blocks_after"], 5)

    r = requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={
            "writes": [
                {"index": 0, "data": block(999)},
                {"index": 1, "data": block(998)},
            ],
            "releases": [],
        },
    )
    body = r.json()
    rep.check("覆盖 0/1 号块成功", r.status_code == 200, r.text)
    rep.check_eq("覆盖不新增占用(new=0)", body["new_blocks"], 0)
    rep.check_eq("覆盖数=2", body["overwrites"], 2)
    rep.check_eq("占用仍为5", body["used_blocks_after"], 5)

    # 读块验证覆盖内容
    r = requests.get(f"{base}/volumes/{vol_a}/blocks/0")
    rep.check(
        "读到的是覆盖后的新内容",
        r.status_code == 200 and r.json()["data"] == block(999),
        r.text,
    )
    r = requests.get(f"{base}/volumes/{vol_a}/blocks/404")
    rep.check("读不存在块返回 404", r.status_code == 404, r.text)

    # ---------- 4. 同批释放抵扣新增 ----------
    # A 占用 5（下标 0..4），保底 4。池：A高水位5 + B保底3 = 8，余量2
    r = requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={
            # 释放 0,1（净 -2），新写 5,6,7（净 +3），净值 +1，批后占用 6
            "writes": [{"index": i, "data": block(200 + i)} for i in (5, 6, 7)],
            "releases": [{"index": 0}, {"index": 1}],
        },
    )
    body = r.json()
    rep.check("释放抵扣新增的混合批成功", r.status_code == 200, r.text)
    rep.check_eq("新块3", body["new_blocks"], 3)
    rep.check_eq("释放2", body["releases_applied"], 2)
    rep.check_eq("批后占用6", body["used_blocks_after"], 6)
    r = requests.get(f"{base}/volumes/{vol_a}/blocks/0")
    rep.check("被释放的块已不可读(404)", r.status_code == 404, r.text)
    status = requests.get(f"{base}/pool").json()
    # A 高水位 max(6,4)=6，B 保底 3，合计 9
    rep.check_eq("池承诺=9", status["committed_blocks"], 9)

    # ---------- 5. 整批退回：失败保留原数据 ----------
    before = requests.get(f"{base}/pool").json()
    r = requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={
            # 余量只有 1：要新占 3 块（8,9,10），释放 1 块（2），净 +2 -> 超
            "writes": [{"index": i, "data": block(300 + i)} for i in (8, 9, 10)],
            "releases": [{"index": 2}],
        },
    )
    rep.check(
        "超余量混合批被 409 整批拒绝",
        r.status_code == 409 and r.json()["error"]["code"] == "pool_invariant_violated",
        r.text,
    )
    after = requests.get(f"{base}/pool").json()
    rep.check("退回后池状态逐字段不变", after == before, json.dumps({"before": before, "after": after}))
    r = requests.get(f"{base}/volumes/{vol_a}/blocks/2")
    rep.check("退回后被'计划释放'的块2仍在", r.status_code == 200, r.text)
    r = requests.get(f"{base}/volumes/{vol_a}/blocks/8")
    rep.check("退回后'计划新写'的块8不存在", r.status_code == 404, r.text)

    # 释放不存在的块 -> 400，同样无副作用
    r = requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={"writes": [], "releases": [{"index": 77}]},
    )
    rep.check("释放未占用块被 400 拒绝", r.status_code == 400, r.text)

    # ---------- 6. 保底调整（单个 + 批量），失败整批退回 ----------
    r = requests.put(f"{base}/volumes/{vol_b}/guarantee", json={"guarantee": 4})
    rep.check("B 保底 3->4 成功（承诺恰好打满10）", r.status_code == 200 and r.json()["guarantee"] == 4, r.text)
    rep.check_eq("池已打满 free=0", requests.get(f"{base}/pool").json()["free_blocks"], 0)

    r = requests.put(f"{base}/volumes/{vol_b}/guarantee", json={"guarantee": 5})
    rep.check("再上调保底超上限被 409 拒绝", r.status_code == 409, r.text)
    rep.check_eq(
        "拒绝后 B 保底仍为 4",
        next(v for v in requests.get(f"{base}/volumes").json() if v["name"] == vol_b)["guarantee"],
        4,
    )

    # 批量保底：一项合法一项非法，整批不生效
    r = requests.post(
        f"{base}/volumes/guarantees:batch",
        json={"items": [
            {"name": vol_a, "guarantee": 2},       # 合法（下调）
            {"name": "no-such-volume", "guarantee": 1},  # 不存在
        ]},
    )
    rep.check("含不存在卷的批量保底整批 404", r.status_code == 404, r.text)
    rep.check_eq(
        "A 保底未被部分改动，仍为4",
        next(v for v in requests.get(f"{base}/volumes").json() if v["name"] == vol_a)["guarantee"],
        4,
    )

    # A 先释放到占用 4，腾出验证空间后再测容量型批量退回
    requests.post(
        f"{base}/volumes/{vol_a}/blocks:batch",
        json={"writes": [], "releases": [{"index": 6}, {"index": 7}]},
    )  # A 占用 6->4，此时承诺 max(4,4)=4 + B保底4 = 8，余量2
    r = requests.post(
        f"{base}/volumes/guarantees:batch",
        json={"items": [
            {"name": vol_a, "guarantee": 9},  # max(4,9)=9
            {"name": vol_b, "guarantee": 2},  # max(0,2)=2，合计 11 > 10
        ]},
    )
    rep.check("容量型批量保底调整被 409 整批退回", r.status_code == 409, r.text)
    vols = {v["name"]: v["guarantee"] for v in requests.get(f"{base}/volumes").json()}
    rep.check("退回后 A、B 保底均保持原值(4/4)", vols.get(vol_a) == 4 and vols.get(vol_b) == 4, str(vols))

    # ---------- 7. 并发争抢余量：留 1 块余量，两边同时各抢 1 块，只许一个成功 ----------
    # 显式重建场景：两卷保底都降为 0，A 占 4、B 占 5，合计 9，池上限 10 -> 余量 1。
    requests.put(f"{base}/volumes/{vol_a}/guarantee", json={"guarantee": 0})
    requests.put(f"{base}/volumes/{vol_b}/guarantee", json={"guarantee": 0})
    b_used = next(v["used_blocks"] for v in requests.get(f"{base}/volumes").json() if v["name"] == vol_b)
    if b_used:
        requests.post(
            f"{base}/volumes/{vol_b}/blocks:batch",
            json={"writes": [], "releases": [{"index": i} for i in range(b_used)]},
        )
    # A 当前占用 4（下标 2,3,4,5），保持不动；B 从零写 5 块 -> 合计 9，余量 1
    r = requests.post(
        f"{base}/volumes/{vol_b}/blocks:batch",
        json={"writes": [{"index": i, "data": block(400 + i)} for i in range(5)], "releases": []},
    )
    rep.check("B 写5块，A4+B5=9，留出1块争抢余量", r.status_code == 200 and r.json()["used_blocks_after"] == 5, r.text)
    rep.check_eq("此刻 free=1", requests.get(f"{base}/pool").json()["free_blocks"], 1)

    barrier = threading.Barrier(2)
    results: dict[str, requests.Response] = {}

    def contender(vol: str, idx: int) -> None:
        barrier.wait()  # 尽量同时发出请求
        results[vol] = requests.post(
            f"{base}/volumes/{vol}/blocks:batch",
            json={"writes": [{"index": idx, "data": block(500 + idx)}], "releases": []},
            timeout=30,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [
            pool.submit(contender, vol_a, 50),
            pool.submit(contender, vol_b, 50),
        ]
        for f in futs:
            f.result()

    codes = sorted(results[v].status_code for v in (vol_a, vol_b))
    rep.check(
        "并发争抢：恰好一个 200、一个 409",
        codes == [200, 409],
        str({v: results[v].status_code for v in results}),
    )
    losers = [v for v in (vol_a, vol_b) if results[v].status_code == 409]
    if losers:
        loser = losers[0]
        rep.check(
            "负方返回不变量错误码且未占块",
            results[loser].json()["error"]["code"] == "pool_invariant_violated"
            and requests.get(f"{base}/volumes/{loser}/blocks/50").status_code == 404,
            results[loser].text,
        )
    else:
        rep.check("负方返回不变量错误码且未占块", False, "无负方，争抢未被拦截")
    final = requests.get(f"{base}/pool").json()
    rep.check_eq("争抢后池仍恰好打满(committed=cap)", final["committed_blocks"], cap)
    rep.check_eq("争抢后 free 仍为 0", final["free_blocks"], 0)

    # ---------- 8. 不变量终态核对 ----------
    s = requests.get(f"{base}/pool").json()
    calc = sum(max(v["used_blocks"], v["guarantee"]) for v in s["volumes"])
    rep.check(
        "终态不变量：sum(max(used,guarantee)) == committed <= cap",
        calc == s["committed_blocks"] and calc <= s["capacity_blocks"],
        json.dumps(s, ensure_ascii=False),
    )
    print(f"\n终态池状态: {json.dumps(s, ensure_ascii=False)}")


if __name__ == "__main__":
    sys.exit(main())
