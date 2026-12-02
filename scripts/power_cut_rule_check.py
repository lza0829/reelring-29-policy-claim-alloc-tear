#!/usr/bin/env python3
"""只属于这一次找槽的走查：改规则的字已写成停录、槽还没被读到就掐断。

验三件事：
  1. 环规事务写成停录但未提交即被进程级掐断 → 重启后环规文字回到「覆盖最旧」；
  2. 六段都还封着，没有半截「已覆盖」；
  3. 进程拉起后环规上的字和这次找槽的结果还在。

依赖 backend 里的测试接缝 REELRING_FAULT=rule-save-kill（在 UPDATE 之后、commit 之前 os._exit）。
用法：.venv/bin/python scripts/power_cut_rule_check.py
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def start(db: str, port: int, fault: str | None = None) -> subprocess.Popen:
    env = dict(os.environ, REELRING_DB=db, PYTHONPATH=str(BACKEND))
    if fault:
        env["REELRING_FAULT"] = fault
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(BACKEND),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/" + urllib.parse.quote("健康"), timeout=1):
                return proc
        except Exception:
            pass
        time.sleep(0.1)
    raise SystemExit("服务起不来")


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="reelring-rule-kill-")
    db = str(Path(tmp) / "reelring.db")
    port = free_port()

    # 1) 正常起库：把六槽写满并封口，环规停在覆盖最旧
    proc = start(db, port)

    def api(method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api" + urllib.parse.quote(path, safe="/?=&-_.~"),
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    api("POST", "/环规", {"frames_per_seg": 4, "full_policy": "覆盖最旧"})
    api("POST", "/机位/1/开录")
    while True:
        _, segs = api("GET", "/片段")
        live = [s for s in segs if s["camera_id"] == 1 and s["state"] in ("写入中", "已封口")]
        if len({s["slot_no"] for s in live}) >= 6 and not any(s["state"] == "写入中" for s in live):
            break
        api("POST", "/采集/送帧", {"camera_id": 1})
    _, rules = api("GET", "/环规")
    if rules["full_policy"] != "覆盖最旧":
        raise SystemExit(f"备场后环规不是覆盖最旧：{rules}")
    _, segs = api("GET", "/片段")
    sealed = [s for s in segs if s["camera_id"] == 1 and s["state"] == "已封口"]
    if len(sealed) != 6:
        raise SystemExit(f"备场后封口段 {len(sealed)}，应六段")
    print(f"备场  环规 {rules['full_policy']}、{len(sealed)} 段封口")
    stop(proc)

    # 2) 带故障注入起库：修改环规写成停录，未提交即掐断
    proc = start(db, port, fault="rule-save-kill")
    try:
        api("POST", "/环规", {"frames_per_seg": 4, "full_policy": "停录"})
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        stop(proc)
        raise SystemExit("改规则写到一半没有掐断")
    if proc.poll() is None or proc.returncode is None:
        raise SystemExit("进程没有退出")
    print(f"掐断  退出码 {proc.returncode}（UPDATE 已写、commit 未执行）")

    # 直接查库，确认事务没落盘
    conn = sqlite3.connect(db)
    try:
        policy = conn.execute("SELECT full_policy FROM ring_rules WHERE id=1").fetchone()[0]
        sealed_n = conn.execute(
            "SELECT COUNT(*) FROM segments WHERE camera_id=1 AND state='已封口'"
        ).fetchone()[0]
    finally:
        conn.close()
    if policy != "覆盖最旧":
        raise SystemExit(f"掐断后库里环规成了 {policy}，应回到覆盖最旧")
    if sealed_n != 6:
        raise SystemExit(f"掐断后库里封口段 {sealed_n}，应六段")

    # 3) 进程拉起后核对
    proc = start(db, port)
    _, rules = api("GET", "/环规")
    _, segs = api("GET", "/片段")
    _, face = api("GET", "/环面?camera_id=1")
    sealed = [s for s in segs if s["camera_id"] == 1 and s["state"] == "已封口"]
    covered = [s for s in segs if s["camera_id"] == 1 and s["state"] == "已覆盖"]
    if rules["full_policy"] != "覆盖最旧":
        raise SystemExit(f"拉起后环规成了 {rules['full_policy']}")
    if len(sealed) != 6 or covered:
        raise SystemExit(f"拉起后封口 {len(sealed)}、已覆盖 {len(covered)}")
    if face["rules"]["full_policy"] != "覆盖最旧":
        raise SystemExit("环面读到的环规和环规页不一致")
    print("拉起  环规页与环面都显示覆盖最旧，六段封着、无已覆盖")
    stop(proc)
    print("通过  改规则写到一半掐断：环规文字回到覆盖最旧，六段都还封着")
    return 0


if __name__ == "__main__":
    sys.exit(main())
