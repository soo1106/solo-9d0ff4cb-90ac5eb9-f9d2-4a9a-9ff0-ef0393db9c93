#!/usr/bin/env python3
"""高压争抢余量压测：N 个线程同时申请同一块有限余量。

预期：成功数恰好等于余量块数，其余全部 409，任何时刻不变量不被突破。
需要先由 e2e_test 的同款方式起服务，或用 BASE_URL 指向已运行实例。
"""
from __future__ import annotations

import base64
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

THREADS = 16
SLACK = 8          # 池余量
CAP = 40           # 池上限
BLOCK = 16


def blk(i: int) -> str:
    return base64.b64encode((f"p{i}-".encode() + b"z" * BLOCK)[:BLOCK]).decode()


def main() -> int:
    base = os.environ.get("BASE_URL")
    proc = None
    if not base:
        tmp = tempfile.mkdtemp(prefix="blockpool-stress-")
        env = os.environ.copy()
        env["BLOCKPOOL_DB_PATH"] = os.path.join(tmp, "s.db")
        env["BLOCKPOOL_CAPACITY"] = str(CAP)
        env["BLOCK_SIZE"] = str(BLOCK)
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env["PYTHONPATH"] = os.pathsep.join(
            [repo_root] + [p for p in sys.path if p and os.path.isdir(p) and p != repo_root]
        )
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, "-P", "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=repo_root, env=env, stdout=subprocess.DEVNULL,
        )
        base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                requests.get(f"{base}/pool", timeout=1)
                break
            except requests.RequestException:
                time.sleep(0.2)

    rid = f"s{int(time.time()*1000)}"
    try:
        # 建一个保底为 (CAP-SLACK) 的卷占住承诺，再建压测卷，余量正好 SLACK
        requests.post(f"{base}/volumes", json={"name": f"hold-{rid}", "guarantee": CAP - SLACK})
        requests.post(f"{base}/volumes", json={"name": f"v-{rid}", "guarantee": 0})
        assert requests.get(f"{base}/pool").json()["free_blocks"] == SLACK

        barrier = threading.Barrier(THREADS)
        outcomes: list[tuple[int, int]] = []
        lock = threading.Lock()

        def worker(tid: int) -> None:
            barrier.wait()
            r = requests.post(
                f"{base}/volumes/v-{rid}/blocks:batch",
                json={"writes": [{"index": tid, "data": blk(tid)}], "releases": []},
                timeout=30,
            )
            with lock:
                outcomes.append((tid, r.status_code))

        with ThreadPoolExecutor(max_workers=THREADS) as ex:
            list(ex.map(worker, range(THREADS)))

        ok = sorted(tid for tid, code in outcomes if code == 200)
        rejected = sorted(tid for tid, code in outcomes if code == 409)
        status = requests.get(f"{base}/pool").json()
        vol = next(v for v in status["volumes"] if v["name"] == f"v-{rid}")

        print(f"线程数={THREADS} 余量={SLACK}")
        print(f"成功={len(ok)} 被409拒绝={len(rejected)} 其他={THREADS-len(ok)-len(rejected)}")
        print(f"压测卷实际占用={vol['used_blocks']} 池承诺={status['committed_blocks']}/{CAP} free={status['free_blocks']}")

        checks = [
            ("成功数恰好等于余量", len(ok) == SLACK),
            ("其余全部 409", len(rejected) == THREADS - SLACK),
            ("压测卷占用等于成功数", vol["used_blocks"] == len(ok)),
            ("不变量未突破", status["committed_blocks"] == CAP and status["free_blocks"] == 0),
        ]
        bad = [n for n, c in checks if not c]
        for n, c in checks:
            print(f"  [{'PASS' if c else 'FAIL'}] {n}")
        return 1 if bad else 0
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=10)


if __name__ == "__main__":
    sys.exit(main())
