#!/usr/bin/env python3
"""找槽脚本：验「这一次找槽听改前，还是听送帧当时环规上那个」。

本仓库实现的语义（脚本所听的语义）是**听送帧当时**：
送帧一开始从环规读一次 full_policy，这一次找槽只认这个值；
送帧过程中环规再怎么变，不影响这一次。
所以「环规刚改成停录，紧接着送下一帧」时应按停录停下：
不新开段、最旧段原样封着、机位变停录——不会出现又盖旧段又拒绝的半次。

如果实现改听「改前那个」（改规则之前的策略），本脚本的
「满卡·改成停录后的下一帧」会失败，这就是两种实现的分界线。
「策略一直是覆盖最旧」的平路在两种实现下都必须过，脚本也单独验。

跑法：
    # 对已起好的服务（docker compose 的 api 在 12600）
    .venv/bin/python scripts/slot_search.py --base http://127.0.0.1:12600

    # 自己起临时库、带故障注入和重启的整条走查
    .venv/bin/python scripts/slot_search.py --ephemeral

脚本只走 HTTP，看到的和页面看到的是同一份状态。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

POLICY_COVER = "覆盖最旧"
POLICY_STOP = "停录"
BACKEND = Path(__file__).resolve().parents[1] / "backend"


class Fail(AssertionError):
    pass


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + "/api" + urllib.parse.quote(path, safe="/?=&-_.~"),
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                text = resp.read().decode()
                return resp.status, (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            text = e.read().decode()
            try:
                parsed = json.loads(text) if text else {}
                detail = parsed.get("detail", text)
            except json.JSONDecodeError:
                detail = text
            return e.code, {"detail": detail}

    def get(self, path):
        return self.call("GET", path)[1]

    def post(self, path, body=None):
        return self.call("POST", path, body)


# ---------- 读写面 ----------

def get_rules(c: Api) -> dict:
    return c.get("/环规")


def set_rule(c: Api, policy: str, frames: int | None = None) -> dict:
    if frames is None:
        frames = get_rules(c)["frames_per_seg"]
    st, body = c.call("POST", "/环规", {"frames_per_seg": frames, "full_policy": policy})
    if st != 200:
        raise Fail(f"改环规失败：{st} {body}")
    return body


def cameras(c: Api) -> dict[int, dict]:
    return {x["id"]: x for x in c.get("/机位")}


def camera(c: Api, cid: int) -> dict:
    return cameras(c)[cid]


def face(c: Api, cid: int) -> dict:
    return c.get(f"/环面?camera_id={cid}")


def segments(c: Api, cid: int | None = None) -> list[dict]:
    rows = c.get("/片段")
    return [s for s in rows if cid is None or s["camera_id"] == cid]


def index_lines(c: Api, cid: int | None = None) -> list[dict]:
    rows = c.get("/索引")
    if cid is None:
        return rows
    name = camera(c, cid)["name"]
    return [i for i in rows if i["camera_name"] == name]


def card_row(c: Api, cid: int) -> dict:
    name = camera(c, cid)["name"]
    return next(r for r in c.get("/卡面") if r["camera_name"] == name)


def frames_per_seg(c: Api) -> int:
    return int(get_rules(c)["frames_per_seg"])


def push(c: Api, cid: int) -> tuple[int, dict]:
    return c.call("POST", "/采集/送帧", {"camera_id": cid})


def push_n(c: Api, cid: int, n: int) -> None:
    for _ in range(n):
        st, body = push(c, cid)
        if st != 200:
            raise Fail(f"送帧应成功，实际 {st} {body}")


def open_rec(c: Api, cid: int) -> None:
    st, body = c.call("POST", f"/机位/{cid}/开录")
    if st != 200:
        raise Fail(f"开录失败：{st} {body}")


def sealed(c: Api, cid: int) -> list[dict]:
    return [s for s in segments(c, cid) if s["state"] == "已封口"]


def writing(c: Api, cid: int) -> list[dict]:
    return [s for s in segments(c, cid) if s["state"] == "写入中"]


def oldest_sealed(c: Api, cid: int) -> dict:
    rows = sealed(c, cid)
    if not rows:
        raise Fail(f"机位 {cid} 没有封口段可供覆盖")
    return min(rows, key=lambda s: s["seq"])


def new_camera(c: Api, label: str, mount: str = "走查") -> int:
    st, body = c.call(
        "POST", "/机位", {"name": f"{label}-{os.getpid()}-{int(time.time() * 1000) % 100000}", "mount": mount}
    )
    if st != 200:
        raise Fail(f"登记机位失败：{st} {body}")
    return body["id"]


def fill_fresh(c: Api, cid: int, sealed_count: int) -> None:
    """新机位的卡是空的：按覆盖最旧写满 sealed_count 段后停手，剩下的槽留空。"""
    set_rule(c, POLICY_COVER)
    open_rec(c, cid)
    fps = frames_per_seg(c)
    for _ in range(sealed_count):
        push_n(c, cid, fps)
    if len(sealed(c, cid)) != sealed_count or writing(c, cid):
        raise Fail(f"新机位 {cid} 未能恰好封口 {sealed_count} 段")


def fill_six(c: Api, cid: int = 1) -> None:
    """把六槽机位归整成「六个槽都已封口、没有在写」。"""
    set_rule(c, POLICY_COVER)
    open_rec(c, cid)
    slots = int(camera(c, cid)["slot_count"])
    fps = frames_per_seg(c)
    for _ in range(120):
        w = writing(c, cid)
        if w:
            push_n(c, cid, fps - int(w[0]["frames"]))
            continue
        if len(sealed(c, cid)) >= slots:
            return
        push_n(c, cid, 1)
    raise Fail(f"机位 {cid} 未能归整成 {slots} 段全封口")


def assert_one_truth(c: Api, cid: int) -> None:
    """环规、采集回执、片段册、索引、环面、卡面、机位必须是同一份状态。"""
    cam = camera(c, cid)
    f = face(c, cid)
    ss = segments(c, cid)
    ls = index_lines(c, cid)
    card = card_row(c, cid)

    if f["camera"]["rec_state"] != cam["rec_state"]:
        raise Fail(f"环面机位状态 {f['camera']['rec_state']} 与机位页 {cam['rec_state']} 不一致")
    if f["rules"] != get_rules(c):
        raise Fail(f"环面环规 {f['rules']} 与环规页 {get_rules(c)} 不一致")

    # 每个槽显示的是该槽 id 最大的活段
    live_by_slot: dict[int, dict] = {}
    for s in ss:
        if s["state"] not in ("写入中", "已封口", "空洞"):
            continue
        slot = int(s["slot_no"])
        if slot not in live_by_slot or s["id"] > live_by_slot[slot]["id"]:
            live_by_slot[slot] = s
    for entry in f["slots"]:
        slot = int(entry["slot_no"])
        s = live_by_slot.get(slot)
        if not s:
            if entry["state"] != "空" or entry["seq"] is not None:
                raise Fail(f"槽 {slot} 环面显示 {entry['state']}，片段册里没有对应活段")
            continue
        for field in ("state", "seq", "frames", "index_state"):
            if entry[field] != s[field]:
                raise Fail(f"槽 {slot} 环面 {field}={entry[field]} 与片段册 {s[field]} 不一致")

    # 卡面计数对着片段册
    counts = {
        "sealed": sum(1 for s in ss if s["state"] == "已封口"),
        "writing": sum(1 for s in ss if s["state"] == "写入中"),
        "holes": sum(1 for s in ss if s["state"] == "空洞"),
    }
    for key, want in counts.items():
        if int(card[key]) != want:
            raise Fail(f"卡面 {key}={card[key]} 与片段册 {want} 不一致")

    # 每段的文件状态对着它那条索引
    latest_line: dict[int, dict] = {}
    for line in ls:
        seg_id = int(line["segment_id"])
        if seg_id not in latest_line or line["id"] > latest_line[seg_id]["id"]:
            latest_line[seg_id] = line
    for s in ss:
        line = latest_line.get(int(s["id"]))
        if line is None:
            raise Fail(f"片段 {s['seq']} 没有索引行")
        if s["index_state"] != line["state"]:
            raise Fail(f"片段 {s['seq']} 文件 {s['index_state']} 与索引 {line['state']} 不一致")


# ---------- 场景 ----------

def check_stop_after_change(c: Api) -> str:
    """满卡，环规刚改成停录，中间不送帧，只送前挡一帧（同一次刷新看环面/片段册/机位）。

    听送帧当时 → 停录：不新开段、最旧原样、机位停录。
    若听改前（改前是覆盖最旧），送帧会盖掉最旧——即「既盖旧段又按停录拒绝或继续录」，
    脚本在这里失败，两种实现据此分界。
    """
    fill_six(c, 1)
    rear = new_camera(c, "后挡走查")
    fill_fresh(c, rear, 2)  # 后挡留两个空槽
    set_rule(c, POLICY_STOP)  # 六槽全封之后才把规则改成停录，中间不送帧
    rear_before = {s["id"]: s["state"] for s in segments(c, rear)}
    rear_idx_before = {i["id"]: i["state"] for i in index_lines(c, rear)}

    six_before = sealed(c, 1)
    if len(six_before) != 6:
        raise Fail(f"改停录之前应有六段封着，实际 {len(six_before)}")
    oldest = oldest_sealed(c, 1)
    before_ids = {s["id"] for s in segments(c, 1)}
    cam_before = camera(c, 1)["rec_state"]
    if cam_before != "录制中":
        raise Fail(f"前置状态应是录制中，实际 {cam_before}")

    st, body = push(c, 1)
    if st != 409:
        raise Fail(f"满卡听停录应被停下，实际 {st} {body}")
    if "卡满" not in str(body.get("detail", "")):
        raise Fail(f"回执应说明卡满停录，实际 {body}")

    # 一次刷新里把环面、片段册、机位三处对比
    after = segments(c, 1)
    f = face(c, 1)
    cam_after = camera(c, 1)["rec_state"]
    if {s["id"] for s in after} - before_ids:
        raise Fail("听停录时不应新开段")
    old_after = next(s for s in after if s["id"] == oldest["id"])
    if old_after["state"] != "已封口" or old_after["index_state"] != "已提交":
        raise Fail(f"最旧段应原样封着，实际 {old_after['state']}/{old_after['index_state']}")
    if len(sealed(c, 1)) != 6:
        raise Fail(f"六段应都还封着，实际 {len(sealed(c, 1))}")
    if cam_after != "停录":
        raise Fail(f"满卡停录时机位应变停录，实际 {cam_after}")
    if f["camera"]["rec_state"] != cam_after:
        raise Fail(f"环面机位状态 {f['camera']['rec_state']} 与机位页 {cam_after} 不是同一次刷新")
    slot_of_old = next(s for s in f["slots"] if s["seq"] == oldest["seq"])
    if slot_of_old["state"] != "已封口":
        raise Fail(f"环面看最旧段（序号 {oldest['seq']}）成了 {slot_of_old['state']}，应仍已封口")
    if f["rules"]["full_policy"] != POLICY_STOP:
        raise Fail(f"环面环规文字是 {f['rules']['full_policy']}，应已是停录")

    rear_after = {s["id"]: s["state"] for s in segments(c, rear)}
    if rear_after != rear_before:
        raise Fail(f"前挡这次动了后挡：{rear_before} -> {rear_after}")
    if any(s["state"] == "已覆盖" for s in segments(c, rear)):
        raise Fail("后挡出现了已覆盖段")
    if {i["id"]: i["state"] for i in index_lines(c, rear)} != rear_idx_before:
        raise Fail("前挡这次动了后挡的索引")

    assert_one_truth(c, 1)
    assert_one_truth(c, rear)
    return "六槽全封、改成停录后送一帧：不新开段、最旧仍封着、机位停录、后挡未动"

    rear_after = {s["id"]: s["state"] for s in segments(c, rear)}
    if rear_after != rear_before:
        raise Fail(f"前挡这次动了后挡：{rear_before} -> {rear_after}")
    if any(s["state"] == "已覆盖" for s in segments(c, rear)):
        raise Fail("后挡出现了已覆盖段")
    if {i["id"]: i["state"] for i in index_lines(c, rear)} != rear_idx_before:
        raise Fail("前挡这次动了后挡的索引")

    assert_one_truth(c, 1)
    assert_one_truth(c, rear)
    return "六槽全封、改成停录后送一帧：不新开段、最旧仍封着、机位停录、后挡未动"


def check_cover_at_push(c: Api) -> str:
    """满卡，环规是覆盖最旧，送一帧：盖最旧、索引作废、新段写上、机位继续录。"""
    fill_six(c, 1)
    set_rule(c, POLICY_COVER)
    oldest = oldest_sealed(c, 1)
    before = {s["id"] for s in segments(c, 1)}
    st, body = push(c, 1)
    if st != 200:
        raise Fail(f"听覆盖最旧应送帧成功，实际 {st} {body}")
    new_ids = {s["id"] for s in segments(c, 1)} - before
    if len(new_ids) != 1:
        raise Fail(f"应新开一段，实际新增 {len(new_ids)}")
    receipt = body
    if receipt["id"] not in new_ids:
        raise Fail("采集回执不是新开的那段")
    old = next(s for s in segments(c, 1) if s["id"] == oldest["id"])
    if old["state"] != "已覆盖" or old["index_state"] != "作废":
        raise Fail(f"最旧段应已覆盖并作废索引，实际 {old['state']}/{old['index_state']}")
    if camera(c, 1)["rec_state"] != "录制中":
        raise Fail("覆盖最旧时机位应继续录")
    if any(i["segment_id"] == oldest["id"] and i["state"] == "已提交" for i in index_lines(c, 1)):
        raise Fail("最旧段的索引应已作废")
    assert_one_truth(c, 1)
    return "满卡覆盖最旧送一帧：新段写上、最旧已覆盖、索引作废、机位继续录"


def check_steady_cover(c: Api) -> str:
    """策略一直是覆盖最旧：送满一段仍会把最旧改成已覆盖并作废索引。"""
    fill_six(c, 1)
    set_rule(c, POLICY_COVER)
    oldest = oldest_sealed(c, 1)
    open_rec(c, 1)
    push_n(c, 1, frames_per_seg(c))
    old = next(s for s in segments(c, 1) if s["id"] == oldest["id"])
    if old["state"] != "已覆盖" or old["index_state"] != "作废":
        raise Fail(f"稳态覆盖最旧，最旧应被盖并作废，实际 {old['state']}/{old['index_state']}")
    if not sealed(c, 1):
        raise Fail("送满一段后卡上应仍有封口段")
    assert_one_truth(c, 1)
    return "策略不变（覆盖最旧）送满一段：最旧被盖、索引作废"


def check_not_full_no_cover(c: Api) -> str:
    """卡没满时把规则改成停录再送一帧，不应凭空盖段。"""
    cid = new_camera(c, "未满走查")
    fill_fresh(c, cid, 2)  # 四槽里两段封口、两槽空
    set_rule(c, POLICY_STOP)
    open_rec(c, cid)
    before = {s["id"]: s["state"] for s in segments(c, cid)}
    sealed_before = len(sealed(c, cid))
    st, body = push(c, cid)
    if st != 200:
        raise Fail(f"卡没满时送帧应成功，实际 {st} {body}")
    if any(s["state"] == "已覆盖" for s in segments(c, cid)):
        raise Fail("卡没满时不该盖任何段")
    after = segments(c, cid)
    for s in after:
        if s["id"] in before and s["state"] != before[s["id"]]:
            raise Fail(f"已有段 {s['seq']} 状态被改：{before[s['id']]} -> {s['state']}")
    if len(sealed(c, cid)) < sealed_before:
        raise Fail("已有封口段凭空消失")
    if camera(c, cid)["rec_state"] != "录制中":
        raise Fail("卡没满时不该停录")
    assert_one_truth(c, cid)
    return "卡没满、环规停录时送帧：不凭空盖段、封口原样、机位继续录"


def check_cross_card_cover(c: Api) -> str:
    """前挡满卡、后挡留空槽；前挡听覆盖最旧盖自己的，不能动后挡。"""
    fill_six(c, 1)
    set_rule(c, POLICY_COVER)
    rear = new_camera(c, "后挡隔离")
    fill_fresh(c, rear, 2)
    rear_before = {s["id"]: (s["state"], s["index_state"]) for s in segments(c, rear)}
    rear_idx = {i["id"]: i["state"] for i in index_lines(c, rear)}
    open_rec(c, 1)
    st, body = push(c, 1)
    if st != 200:
        raise Fail(f"前挡送帧应成功，实际 {st} {body}")
    rear_after = {s["id"]: (s["state"], s["index_state"]) for s in segments(c, rear)}
    if rear_after != rear_before:
        raise Fail(f"前挡覆盖动到了后挡：{rear_before} -> {rear_after}")
    if {i["id"]: i["state"] for i in index_lines(c, rear)} != rear_idx:
        raise Fail("前挡覆盖动到了后挡索引")
    assert_one_truth(c, 1)
    assert_one_truth(c, rear)
    return "前挡满卡覆盖自己的最旧，后挡封口与索引一段未动"


def check_rule_failure_atomic(c: Api) -> str:
    """改规则失败时环规文字和已封口都回到改前。"""
    fill_six(c, 1)
    ring_before = get_rules(c)
    seven_before = {s["id"]: s["state"] for s in segments(c, 1)}
    st, body = c.call(
        "POST", "/环规", {"frames_per_seg": ring_before["frames_per_seg"], "full_policy": "乱写"}
    )
    if st != 400:
        raise Fail(f"非法卡满策略应被拒，实际 {st} {body}")
    if get_rules(c) != ring_before:
        raise Fail(f"改规则失败后环规变了：{ring_before} -> {get_rules(c)}")
    if {s["id"]: s["state"] for s in segments(c, 1)} != seven_before:
        raise Fail("改规则失败后封口段被动了")
    assert_one_truth(c, 1)
    return "改规则被拒：环规文字与六段封口都停在改前"


def check_push_failure_atomic(c: Api) -> str:
    """送帧失败时，封口、索引、机位录制状态回到这一次之前。"""
    cid = new_camera(c, "失败回滚")
    fill_fresh(c, cid, 2)
    # 先停录，再送帧：应当在任何改动之前就失败
    st, body = c.call("POST", f"/机位/{cid}/停录")
    if st != 200:
        raise Fail(f"停录失败：{st} {body}")
    before = {s["id"]: (s["state"], s["index_state"]) for s in segments(c, cid)}
    st, body = push(c, cid)
    if st != 409:
        raise Fail(f"停录机位送帧应被拒，实际 {st} {body}")
    if {s["id"]: (s["state"], s["index_state"]) for s in segments(c, cid)} != before:
        raise Fail("送帧失败后片段状态被动了")
    if camera(c, cid)["rec_state"] != "停录":
        raise Fail("送帧失败后机位录制状态变了")
    assert_one_truth(c, cid)
    return "送帧被拒：片段、索引、机位状态均停在这一次之前"


def run_live(c: Api, script_policy: str) -> int:
    """对已起的服务跑。第一步先核对现环规：不一致就失败并让你去改，改到一致才继续。

    script_policy 是本脚本所听的语义：送帧当时环规。
    现环规与所听不同时，第一条用例先失败并提示去环规页改；改到一致再跑就进入对拍。
    """
    now = get_rules(c)
    print(f"服务 {c.base} · 现环规 {now}")
    print(f"脚本所听：送帧当时环规 = {script_policy}\n")

    failed = 0

    def check_policy_matches(_c: Api):
        now = get_rules(c)
        if now["full_policy"] != script_policy:
            raise Fail(
                f"现环规是「{now['full_policy']}」，脚本听「{script_policy}」；"
                "先在环规页改到与所听策略一致再跑"
            )
        return f"现环规「{now['full_policy']}」与脚本所听一致"

    checks = [
        ("现环规对得上所听策略", check_policy_matches),
        ("满卡·改成停录后的下一帧", check_stop_after_change),
        ("满卡·覆盖最旧·送一帧", check_cover_at_push),
        ("策略不变·覆盖最旧·送满一段", check_steady_cover),
        ("卡没满·停录不凭空盖段", check_not_full_no_cover),
        ("前挡覆盖不动后挡", check_cross_card_cover),
        ("改规则失败·封口还在", check_rule_failure_atomic),
        ("送帧失败·状态回滚", check_push_failure_atomic),
    ]
    for name, fn in checks:
        try:
            msg = fn(c)
            print(f"通过  {name}：{msg}")
        except Fail as e:
            failed += 1
            print(f"失败  {name}：{e}")
    # 收尾：环规放回所听语义的起点，方便到页面上按同一顺序走查
    try:
        set_rule(c, script_policy)
    except Exception as e:
        print(f"警告  收尾时没能把环规放回 {script_policy}：{e}")
    return 0 if not failed else 1


# ---------- 临时库：故障注入 + 重启 ----------

def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(db_path: str, port: int, fault: str | None = None) -> subprocess.Popen:
    env = dict(os.environ)
    env["REELRING_DB"] = db_path
    env["PYTHONPATH"] = str(BACKEND)
    if fault:
        env["REELRING_FAULT"] = fault
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(BACKEND),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            with urllib.request.urlopen(base + "/api/%E5%81%A5%E5%BA%B7", timeout=1) as r:
                if r.status == 200:
                    return proc
        except Exception:
            pass
        if proc.poll() is not None:
            raise Fail(f"服务起不来（退出码 {proc.poll()}）")
        time.sleep(0.1)
    proc.kill()
    raise Fail("服务启动超时")


def stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def run_ephemeral() -> int:
    tmp = tempfile.mkdtemp(prefix="reelring-slot-")
    db_path = str(Path(tmp) / "reelring.db")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    failed = 0
    notes: list[str] = []

    def step(name, fn):
        nonlocal failed
        try:
            msg = fn()
            print(f"通过  {name}：{msg}")
        except Fail as e:
            failed += 1
            print(f"失败  {name}：{e}")

    # 1) 正常起库，归整出六段封口，后挡留两个空槽
    proc = start_server(db_path, port)
    c = Api(base)
    rear = None

    def setup():
        nonlocal rear
        fill_six(c, 1)
        set_rule(c, POLICY_COVER)
        rear = new_camera(c, "后挡走查")
        fill_fresh(c, rear, 2)
        before = {s["id"]: s["state"] for s in segments(c, 1)}
        if len(sealed(c, 1)) != 6 or writing(c, 1):
            raise Fail("未备好六段封口")
        if any(s["state"] == "已覆盖" for s in segments(c, 1)):
            raise Fail("六段封口里不该有已覆盖")
        return "六槽全封、后挡两段封口留两空槽"

    step("临时库·备场", setup)

    # 2) 覆盖到一半出故障：应整次回滚
    stop_server(proc)
    proc = start_server(db_path, port, fault="slot-after-cover")

    def cover_fault():
        oldest = oldest_sealed(c, 1)
        before = {s["id"]: s["state"] for s in segments(c, 1)}
        ids_before = {s["id"] for s in segments(c, 1)}
        idx_before = {i["id"]: i["state"] for i in index_lines(c, 1)}
        st, body = push(c, 1)
        if st != 500:
            raise Fail(f"故障注入应返回 500，实际 {st} {body}")
        after = segments(c, 1)
        if {s["id"] for s in after} - ids_before:
            raise Fail("故障后仍留下了新段")
        old = next(s for s in after if s["id"] == oldest["id"])
        if old["state"] != "已封口" or old["index_state"] != "已提交":
            raise Fail(f"故障后最旧段没回到封着：{old['state']}/{old['index_state']}")
        if {s["id"]: s["state"] for s in after} != before:
            raise Fail("故障后片段状态没回到这一次之前")
        if {i["id"]: i["state"] for i in index_lines(c, 1)} != idx_before:
            raise Fail("故障后索引没回到这一次之前")
        if camera(c, 1)["rec_state"] != "录制中":
            raise Fail(f"故障后机位录制状态被改成了 {camera(c, 1)['rec_state']}")
        assert_one_truth(c, 1)
        return "覆盖写到一半出错：封口、索引、机位录制状态全回到这一次之前"

    step("故障注入·找槽半途出错回滚", cover_fault)
    stop_server(proc)

    # 3) 正常起库，改停录送一帧；重启后字和结果还在
    proc = start_server(db_path, port)

    def stop_after_change():
        fill_six(c, 1)
        set_rule(c, POLICY_STOP)
        oldest = oldest_sealed(c, 1)
        ids_before = {s["id"] for s in segments(c, 1)}
        rear_before = {s["id"]: (s["state"], s["index_state"]) for s in segments(c, rear)}
        st, body = push(c, 1)
        if st != 409:
            raise Fail(f"应停录，实际 {st} {body}")
        if {s["id"] for s in segments(c, 1)} - ids_before:
            raise Fail("停录下不该新开段")
        old = next(s for s in segments(c, 1) if s["id"] == oldest["id"])
        if old["state"] != "已封口":
            raise Fail("停录下最旧段应仍封着")
        if camera(c, 1)["rec_state"] != "停录":
            raise Fail("停录下机位应变停录")
        if {s["id"]: (s["state"], s["index_state"]) for s in segments(c, rear)} != rear_before:
            raise Fail("前挡这次动了后挡")
        assert_one_truth(c, 1)
        return "改成停录后的下一帧：停录、不新开段、最旧仍封着"

    step("临时库·改成停录后的下一帧", stop_after_change)
    stop_server(proc)
    proc = start_server(db_path, port)

    def after_restart():
        r = get_rules(c)
        if r["full_policy"] != POLICY_STOP:
            raise Fail(f"重启后环规成了 {r['full_policy']}，应还是停录")
        f = face(c, 1)
        if f["camera"]["rec_state"] != "停录":
            raise Fail(f"重启后机位状态成了 {f['camera']['rec_state']}")
        if len([s for s in f["slots"] if s["state"] == "已封口"]) != 6:
            raise Fail("重启后六段封口不全")
        if any(s["state"] == "已覆盖" for s in segments(c, 1)):
            raise Fail("重启后凭空多了已覆盖段")
        assert_one_truth(c, 1)
        return "重启后环规上的字是停录、六段仍封着、机位停录"

    step("重启·字和找槽结果还在", after_restart)

    # 4) 改回覆盖最旧再送满一段，最旧被盖；重启后仍在
    def cover_after_stop():
        set_rule(c, POLICY_COVER)
        open_rec(c, 1)
        oldest = oldest_sealed(c, 1)
        push_n(c, 1, frames_per_seg(c))
        old = next(s for s in segments(c, 1) if s["id"] == oldest["id"])
        if old["state"] != "已覆盖" or old["index_state"] != "作废":
            raise Fail(f"改回覆盖最旧送满一段，最旧应被盖，实际 {old['state']}/{old['index_state']}")
        if any(i["segment_id"] == oldest["id"] and i["state"] == "已提交" for i in index_lines(c, 1)):
            raise Fail("被盖段的索引应作废")
        assert_one_truth(c, 1)
        return "改回覆盖最旧送满一段：最旧被盖、索引作废"

    step("临时库·改回覆盖最旧送满一段", cover_after_stop)
    stop_server(proc)
    proc = start_server(db_path, port)

    def cover_persist():
        r = get_rules(c)
        if r["full_policy"] != POLICY_COVER:
            raise Fail("重启后环规不是覆盖最旧")
        if not any(s["state"] == "已覆盖" and s["index_state"] == "作废" for s in segments(c, 1)):
            raise Fail("重启后找不到被盖掉的段和作废索引")
        if len(sealed(c, 1)) != 6:
            raise Fail(f"重启后封口段数不对：{len(sealed(c, 1))}")
        assert_one_truth(c, 1)
        return "重启后环规覆盖最旧、被盖段与作废索引仍在"

    step("重启·覆盖结果还在", cover_persist)
    stop_server(proc)

    # 5) 改规则的字写成停录、槽还没被读到就掐断：环规回到覆盖最旧、六段仍封着
    proc = start_server(db_path, port, fault="rule-save-kill")

    def rule_kill():
        before = get_rules(c)
        if before["full_policy"] != POLICY_COVER:
            raise Fail(f"掐断前环规应是覆盖最旧，实际 {before['full_policy']}")
        try:
            c.call("POST", "/环规", {"frames_per_seg": before["frames_per_seg"], "full_policy": POLICY_STOP})
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            raise Fail("改规则写到一半没有掐断")
        if proc.poll() is None:
            raise Fail("进程仍在")
        return f"改规则事务写到停录字、未提交即掐断（退出码 {proc.returncode}）"

    step("临时库·改规则写到一半掐断", rule_kill)

    proc = start_server(db_path, port)

    def rule_kill_recovered():
        r = get_rules(c)
        if r["full_policy"] != POLICY_COVER:
            raise Fail(f"掐断重启后环规成了 {r['full_policy']}，应回到覆盖最旧")
        f = face(c, 1)
        if len([s for s in f["slots"] if s["state"] == "已封口"]) != 6:
            raise Fail("掐断重启后六段封口不全")
        if any(s["state"] == "已覆盖" and s["index_state"] != "作废" for s in segments(c, 1)):
            raise Fail("掐断重启后出现半截状态")
        assert_one_truth(c, 1)
        return "进程拉起后环规上的字回到覆盖最旧、六段都还封着"

    step("临时库·掐断重启后核对", rule_kill_recovered)
    stop_server(proc)

    if failed:
        print(f"\n{failed} 条未过。")
    else:
        print("\n临时库整条走查全过。")
    return 0 if not failed else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:12600")
    parser.add_argument(
        "--policy",
        choices=[POLICY_STOP, POLICY_COVER],
        default=POLICY_STOP,
        help="脚本所听的策略（送帧当时环规）；现环规须与之一致，否则第一条用例先失败",
    )
    parser.add_argument("--ephemeral", action="store_true", help="自起临时库，含故障注入与重启")
    args = parser.parse_args()
    if args.ephemeral:
        return run_ephemeral()
    return run_live(Api(args.base), args.policy)


if __name__ == "__main__":
    sys.exit(main())
