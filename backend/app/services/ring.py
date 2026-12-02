from __future__ import annotations
import os
from fastapi import HTTPException
from app.services.common import now_iso, row_dict


POLICY_COVER = "覆盖最旧"
POLICY_STOP = "停录"


class SlotSearchStopped(Exception):
    """找槽按停录收尾。这不是故障：调用方提交停录状态后返回 409。"""

    def __init__(self, detail: str):
        super().__init__(detail)
        self.detail = detail


def _fault_point(name: str) -> None:
    """测试接缝：REELRING_FAULT=<name> 在指定点抛出/掐断，用来验事务回滚。"""
    mode = os.environ.get("REELRING_FAULT")
    if not mode:
        return
    base = mode[: -len("-kill")] if mode.endswith("-kill") else mode
    if base != name:
        return
    if mode.endswith("-kill"):
        os._exit(1)
    raise RuntimeError(f"注入故障：{name}")


def rules(conn):
    return conn.execute("SELECT * FROM ring_rules WHERE id=1").fetchone()


def camera(conn, camera_id: int):
    row = conn.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "机位不存在")
    return row


def card_for(conn, camera_id: int):
    row = conn.execute("SELECT * FROM media_cards WHERE camera_id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "这台机位没有卡")
    return row


def open_segment(conn, camera_id: int):
    return conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND state='写入中' ORDER BY id DESC LIMIT 1",
        (camera_id,),
    ).fetchone()


def _next_seq(conn, camera_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 AS n FROM segments WHERE camera_id=?",
        (camera_id,),
    ).fetchone()
    return int(row["n"])


def _seal(conn, seg_id: int, frames: int) -> None:
    conn.execute(
        """UPDATE segments
           SET frames=?, state='已封口', index_state='已提交', sealed_at=?
           WHERE id=?""",
        (frames, now_iso(), seg_id),
    )
    conn.execute(
        "UPDATE index_lines SET state='已提交', at=? WHERE segment_id=? AND state='未提交'",
        (now_iso(), seg_id),
    )


def find_slot(conn, camera_id: int, policy: str) -> int:
    """这一次找槽只按传进来的一个策略。

    policy 由调用方在送帧当时从环规读一次后传入；这里不读环规，也不存副本。
    空槽优先。满卡时：听覆盖最旧就盖本机位最旧的封口段；听停录就停。
    """
    card = card_for(conn, camera_id)
    occupied = conn.execute(
        "SELECT slot_no FROM segments WHERE camera_id=? AND state IN ('写入中','已封口')",
        (camera_id,),
    ).fetchall()
    used = {int(r["slot_no"]) for r in occupied}
    for n in range(int(card["slot_count"])):
        if n not in used:
            return n
    if policy != POLICY_COVER:
        raise SlotSearchStopped("卡满，按停录停下")
    oldest = conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND state='已封口' ORDER BY seq ASC LIMIT 1",
        (camera_id,),
    ).fetchone()
    if not oldest:
        raise SlotSearchStopped("没有可覆盖的封口片段")
    conn.execute(
        "UPDATE segments SET state='已覆盖', index_state='作废' WHERE id=?", (oldest["id"],)
    )
    conn.execute(
        "UPDATE index_lines SET state='作废', at=? WHERE segment_id=? AND state='已提交'",
        (now_iso(), oldest["id"]),
    )
    return int(oldest["slot_no"])


def alloc_slot(conn, camera_id: int) -> int:
    """按送帧当下的环规找槽（兼容旧调用名）。"""
    return find_slot(conn, camera_id, rules(conn)["full_policy"])


def start_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='录制中' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def stop_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def push_frame(conn, camera_id: int):
    """送一帧。整次要么全落，要么全退。

    环规在送帧这一刻读一次，找槽只认这一次读到的策略。
    满卡听停录是收尾而不是故障：槽上的封口原样，机位停录，随事务一起提交。
    其它任何异常都由事务回滚，封口、索引、录制状态都回到这次之前。
    """
    cam = camera(conn, camera_id)
    if cam["rec_state"] != "录制中":
        raise HTTPException(409, "机位未在录制")

    rule = rules(conn)
    policy = rule["full_policy"]
    frames_per_seg = int(rule["frames_per_seg"])
    seg = open_segment(conn, camera_id)
    if not seg:
        try:
            slot = find_slot(conn, camera_id, policy)
        except SlotSearchStopped as e:
            conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
            return {"stopped": True, "detail": e.detail, "camera_id": camera_id}
        _fault_point("slot-after-cover")
        cur = conn.execute(
            """INSERT INTO segments(camera_id, slot_no, seq, state, frames, index_state, opened_at)
               VALUES (?,?,?,'写入中',0,'未提交',?)""",
            (camera_id, slot, _next_seq(conn, camera_id), now_iso()),
        )
        conn.execute(
            "INSERT INTO index_lines(segment_id, state, at) VALUES (?,?,?)",
            (cur.lastrowid, "未提交", now_iso()),
        )
        seg = conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()

    frames = int(seg["frames"]) + 1
    if frames >= frames_per_seg:
        _seal(conn, seg["id"], frames)
    else:
        conn.execute("UPDATE segments SET frames=? WHERE id=?", (frames, seg["id"]))
    return row_dict(conn.execute("SELECT * FROM segments WHERE id=?", (seg["id"],)).fetchone())


def power_cut(conn, camera_id: int):
    camera(conn, camera_id)
    seg = open_segment(conn, camera_id)
    if seg:
        conn.execute("UPDATE segments SET state='空洞' WHERE id=?", (seg["id"],))
        conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
        result = "在写片段变成空洞，索引仍未提交"
        seg_id = seg["id"]
    else:
        result = "没有在写片段"
        seg_id = None
    cur = conn.execute(
        "INSERT INTO power_cuts(camera_id, segment_id, result, at) VALUES (?,?,?,?)",
        (camera_id, seg_id, result, now_iso()),
    )
    return row_dict(conn.execute("SELECT * FROM power_cuts WHERE id=?", (cur.lastrowid,)).fetchone())


def ring_face(conn, camera_id: int):
    card = card_for(conn, camera_id)
    segs = conn.execute(
        """SELECT * FROM segments
           WHERE camera_id=? AND state IN ('写入中','已封口','空洞')
           ORDER BY id DESC""",
        (camera_id,),
    ).fetchall()
    by_slot: dict[int, object] = {}
    for s in segs:
        by_slot.setdefault(int(s["slot_no"]), s)
    slots = []
    for n in range(int(card["slot_count"])):
        s = by_slot.get(n)
        slots.append(
            {
                "slot_no": n,
                "state": s["state"] if s else "空",
                "seq": s["seq"] if s else None,
                "frames": s["frames"] if s else 0,
                "index_state": s["index_state"] if s else None,
                "segment_id": s["id"] if s else None,
            }
        )
    return {
        "camera": row_dict(camera(conn, camera_id)),
        "card": row_dict(card),
        "rules": row_dict(rules(conn)),
        "slots": slots,
    }
