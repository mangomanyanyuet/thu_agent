"""会话级擦除（L2）：整会话删除 + 重置节点状态。

L2 的验收标准是「不再进入任何 Agent 上下文」，因此必须同时清理：

  1. 主库（sid 维度）：message / audit_trace / risk_flag / fy_record /
     diary_entry / session（含 summary、cbt_stage、school 等节点状态）。
  2. 主库（uid 维度，历史会话的影响源）：risk_flag 已按 sid 删；
     daily_record 的 source='chat' 记录按剩余 message 重算；
     user_profile 因 merge_list_field 无 fact→message 溯源，默认按用户清空。
  3. checkpoints.sqlite 的 checkpoints / writes（thread_id = session_id）。
  4. data/traces/agent-*.jsonl 中 session_id 命中的事件行。
  5. 运行时内存：tracer._buffer 与 simulate._PATIENTS。

不处理（与对话原话无关）：scale_score、risk_rule_version/audit、
auth_token、app_user、source='companion' 或 source IS NULL 的 daily_record、
frontend/dist、git 历史。

主库与 checkpoint 是两个独立 SQLite 文件，无法单事务；各步骤均幂等，
重复调用返回全 0 计数。调用方应在停写窗口内执行，或至少保证无并发写。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent
sys.path.insert(0, str(_BACKEND))

from config import get_settings  # noqa: E402

# session 表承载的「节点/流派状态」字段，重置节点状态时一并删除该行
RESET_STATE_FIELDS = ("summary", "cbt_stage", "last_risk", "interrupted", "school")

# user_profile 的增量合并列表字段（merge_list_field 无来源标记）
PROFILE_LIST_FIELDS = (
    "personality_traits", "coping_style", "social_support",
    "known_triggers", "events", "preferences",
)

_DDL_LOG = """
CREATE TABLE IF NOT EXISTS erasure_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  actor TEXT DEFAULT '',
  level TEXT DEFAULT 'L2',
  reset_state INTEGER DEFAULT 1,
  profile_policy TEXT DEFAULT 'clear',
  counts_json TEXT DEFAULT '{}',
  reason TEXT DEFAULT '',
  ts TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_erasure_session ON erasure_log(session_id);
"""


def main_db() -> str:
    url = get_settings().database_url
    return url.split("sqlite:///")[-1]


def ckpt_db() -> str:
    return get_settings().checkpoint_conn


def traces_dir() -> Path:
    return _BACKEND.parent / "data" / "traces"


def ensure_log_table(conn: sqlite3.Connection) -> None:
    conn.executescript(_DDL_LOG)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row_count(conn: sqlite3.Connection, sql: str, args: tuple) -> int:
    return conn.execute("SELECT COUNT(*) FROM (" + sql + ")", args).fetchone()[0]


def _del(conn: sqlite3.Connection, sql: str, args: tuple) -> int:
    cur = conn.execute(sql, args)
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def _rebuild_chat_daily(conn: sqlite3.Connection, uid: str, days: list[str]) -> dict:
    """按剩余 message 重算受影响日期的 source='chat' 每日记录。

    persist_daily_from_chat 是「同日多会话合并 + 原话累积 + 逐轮聚合」，
    聚合值无法反推来源，只能从剩余消息重建（L2 要求注入块不含被删内容）。
    source='companion' 与 source IS NULL 的记录属独立链路，不动。
    """
    out = {"rebuilt": 0, "removed": 0}
    order = ["none", "low", "moderate", "high", "imminent"]
    for day in sorted(set(days)):
        rec = conn.execute(
            "SELECT id FROM daily_record WHERE user_id=? AND date=? "
            "AND json_extract(COALESCE(narrative_analysis,'{}'), '$.source')='chat'",
            (uid, day),
        ).fetchone()
        if rec is None:
            continue
        msgs = conn.execute(
            "SELECT m.role, m.content, m.emotion, m.risk_level, m.ts, "
            "m.session_id FROM message m "
            "JOIN session s ON s.id=m.session_id "
            "WHERE s.user_id=? AND substr(m.ts,1,10)=? ORDER BY m.id ASC",
            (uid, day),
        ).fetchall()
        if not msgs:
            _del(conn, "DELETE FROM daily_record WHERE id=?", (rec["id"],))
            out["removed"] += 1
            continue
        users = [m for m in msgs if m["role"] == "user"]
        transcript = "\n".join((m["content"] or "").strip() for m in users)[-2000:]
        dist: dict[str, int] = {}
        for m in users:
            label = (m["emotion"] or "").strip()
            if label:
                dist[label] = dist.get(label, 0) + 1
        dominant = max(dist, key=dist.get) if dist else ""
        risk = "none"
        for m in msgs:
            lv = m["risk_level"] or "none"
            if lv in order and order.index(lv) > order.index(risk):
                risk = lv
        summary = f"对话 {len(users)} 轮"
        if dominant:
            summary += f"；主导情绪 {dominant}"
        if risk != "none":
            summary += f"；最高风险 {risk}"
        # L2：溯源必须只指向仍存在的会话，否则顶栏会标出"已沉淀"
        # 但每日记录里已无该会话内容。
        sids = list(dict.fromkeys(
            str(m["session_id"]) for m in msgs if m["session_id"]))
        na = {"source": "chat", "turns": len(users),
              "emotion_distribution": dist, "risk_level": risk,
              "session_ids": sids}
        conn.execute(
            "UPDATE daily_record SET transcript=?, narrative=?, "
            "narrative_analysis=?, modality_summary=? WHERE id=?",
            (transcript, summary, json.dumps(na, ensure_ascii=False), summary, rec["id"]),
        )
        out["rebuilt"] += 1
    return out


def _purge_trace_files(session_id: str, from_turn: int | None = None,
                       cut_ts: str = "") -> dict:
    """按 session_id（可加轮次下界）过滤重写 jsonl 事件文件（原子替换）。

    from_turn=None 时等价于整会话擦除，保持逐字一致的行为。
    """
    from tracer import _erase_hit

    out = {"files": 0, "lines_removed": 0}
    d = traces_dir()
    if not d.exists():
        return out
    for p in sorted(d.glob("agent-*.jsonl")):
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        except OSError:
            continue
        kept, removed = [], 0
        for line in lines:
            if not line.strip():
                kept.append(line)
                continue
            try:
                ev = json.loads(line)
            except Exception:  # noqa: BLE001 坏行原样保留
                kept.append(line)
                continue
            if _erase_hit(ev, session_id, from_turn, cut_ts):
                removed += 1
            else:
                kept.append(line)
        if not removed:
            continue
        tmp = p.with_suffix(".jsonl.erasing")
        tmp.write_text("".join(kept), encoding="utf-8")
        os.chmod(tmp, p.stat().st_mode)
        os.replace(tmp, p)
        out["files"] += 1
        out["lines_removed"] += removed
    return out


def _purge_memory(session_id: str, from_turn: int | None = None,
                  cut_ts: str = "") -> dict:
    out = {"tracer_events": 0, "patient_dropped": False}
    try:
        import tracer
        out["tracer_events"] = tracer.purge(session_id, from_turn, cut_ts)
    except Exception:  # noqa: BLE001
        pass
    try:
        import simulate
        simulate.drop_patient(session_id)
        out["patient_dropped"] = True
    except Exception:  # noqa: BLE001
        pass
    return out


def preview(session_id: str) -> dict:
    """只报告将影响的行数，不写任何数据（CLI --dry-run / 验收用）。"""
    c = sqlite3.connect(f"file:{main_db()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    sess = c.execute("SELECT * FROM session WHERE id=?", (session_id,)).fetchone()
    out = {"session_id": session_id, "exists": sess is not None,
           "user_id": sess["user_id"] if sess else "",
           "main": {}, "checkpoint": {}, "trace_files": {}}
    for t in ("message", "audit_trace", "risk_flag", "fy_record", "diary_entry"):
        out["main"][t] = _row_count(c, f"SELECT 1 FROM {t} WHERE session_id=?", (session_id,))
    # session 表主键是 id，不是 session_id
    out["main"]["session"] = _row_count(c, "SELECT 1 FROM session WHERE id=?", (session_id,))
    if sess:
        out["main"]["user_profile"] = _row_count(
            c, "SELECT 1 FROM user_profile WHERE user_id=?", (sess["user_id"],))
    c.close()
    k = sqlite3.connect(f"file:{ckpt_db()}?mode=ro", uri=True)
    for t in ("checkpoints", "writes"):
        out["checkpoint"][t] = _row_count(k, f"SELECT 1 FROM {t} WHERE thread_id=?", (session_id,))
    k.close()
    d = traces_dir()
    if d.exists():
        for p in sorted(d.glob("agent-*.jsonl")):
            n = sum(1 for line in p.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip() and f'"session_id": "{session_id}"' in line)
            if n:
                out["trace_files"][p.name] = n
    return out


def erase_session(session_id: str, actor: str = "", reason: str = "",
                  level: str = "L2", reset_state: bool = True,
                  profile_policy: str = "clear",
                  expected_user_id: str | None = None,
                  dry_run: bool = False) -> dict:
    """整会话擦除。expected_user_id 非空时做归属校验（防越权）。"""
    if profile_policy not in ("clear", "keep"):
        raise ValueError("profile_policy 必须是 clear 或 keep")
    if level != "L2":
        raise ValueError("当前仅实现 L2")

    conn = sqlite3.connect(main_db(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        ensure_log_table(conn)
        sess = conn.execute("SELECT * FROM session WHERE id=?", (session_id,)).fetchone()
        if sess is None:
            # 幂等：已擦除或本来就不存在
            return {"ok": True, "already_erased": True, "session_id": session_id,
                    "level": level, "counts": {}}
        uid = sess["user_id"]
        if expected_user_id is not None and uid != expected_user_id:
            raise PermissionError("无权擦除该会话")

        counts: dict[str, int] = {}
        # 受影响日期：被删会话所有消息的时间戳日期（用于重算 chat 每日记录）
        days = [r[0][:10] for r in conn.execute(
            "SELECT ts FROM message WHERE session_id=? AND ts!=''", (session_id,)).fetchall()]

        if dry_run:
            return preview(session_id)

        conn.execute("BEGIN")
        try:
            # ---- 1) 主库 sid 维度 ----
            for t in ("message", "audit_trace", "risk_flag", "fy_record",
                      "diary_entry"):
                counts[t] = _del(conn, f"DELETE FROM {t} WHERE session_id=?", (session_id,))
            # session 表主键为 id；删掉整行即重置 summary/cbt_stage/school 等节点状态
            counts["session"] = _del(conn, "DELETE FROM session WHERE id=?", (session_id,))

            # ---- 2) 跨会话记忆块（历史对话对后续会话的影响）----
            daily = _rebuild_chat_daily(conn, uid, [d for d in days if d])
            counts["daily_record_rebuilt"] = daily["rebuilt"]
            counts["daily_record_removed"] = daily["removed"]
            if profile_policy == "clear":
                sets = ", ".join(f"{f}='[]'" for f in PROFILE_LIST_FIELDS)
                counts["user_profile_cleared"] = _del(
                    conn, f"UPDATE user_profile SET {sets} WHERE user_id=?", (uid,))
            else:
                counts["user_profile_cleared"] = 0

            # ---- 3) 擦除审计（不存原话）----
            counts["reset_state_fields"] = len(RESET_STATE_FIELDS) if reset_state else 0
            conn.execute(
                "INSERT INTO erasure_log(session_id,user_id,actor,level,reset_state,"
                "profile_policy,counts_json,reason,ts) VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, uid, actor, level, int(reset_state), profile_policy,
                 json.dumps(counts, ensure_ascii=False), reason[:200], _now()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    # ---- 4) checkpoint：thread_id 天然按会话隔离 ----
    k = sqlite3.connect(ckpt_db(), timeout=30)
    try:
        k.execute("PRAGMA busy_timeout=30000")
        k.execute("BEGIN")
        for t in ("writes", "checkpoints"):
            counts[f"ckpt_{t}"] = _del(k, f"DELETE FROM {t} WHERE thread_id=?", (session_id,))
        k.commit()
    except Exception:
        k.rollback()
        raise
    finally:
        k.close()

    # ---- 5) 轨迹文件 + 运行时内存 ----
    tf = _purge_trace_files(session_id)
    counts["trace_files"] = tf["files"]
    counts["trace_lines_removed"] = tf["lines_removed"]
    mem = _purge_memory(session_id)
    counts.update(mem)

    return {
        "ok": True, "already_erased": False, "session_id": session_id,
        "user_id": uid, "level": level, "reset_state": reset_state,
        "profile_policy": profile_policy, "actor": actor,
        "reset_fields": list(RESET_STATE_FIELDS) if reset_state else [],
        "counts": counts,
    }



# ------------------------------------------------------- 尾部截断擦除（L2.5）
# 裁剪保留 checkpoint 时只留这些 channel：其余都是跨轮累积的派生状态
# （rolling_summary 实测含被删轮原话、risk_level 是 keep_max 单调、
#  fy_record/risk_evidence/emotion/facts 无逐轮溯源），逐字段清洗既难穷举
#  又无法证明 L2，因此统一重置为「剩余历史消息 + 零状态」。
CKPT_KEEP_CHANNELS = ("messages", "user_id", "session_id", "school", "turn")


def _ts_floor(ts: str, slack_sec: int = 2) -> str:
    """cut_ts 减 slack_sec：audit_trace / risk_flag 的 ts 与 message.ts 有 0~2s 偏差。"""
    from datetime import datetime, timedelta

    try:
        return (datetime.fromisoformat(ts) - timedelta(seconds=slack_sec)).isoformat()
    except Exception:  # noqa: BLE001
        return ""


def _turn_cutpoint(conn: sqlite3.Connection, session_id: str,
                    from_turn: int) -> dict:
    """定位第 from_turn 轮的切点：user 消息 id / ts 与该会话总轮数。

    轮次口径与主库一致：role='user' 的第 n 条即第 n 轮；checkpoint 的
    channel_values.messages 只存 HumanMessage，长度恒等于 turn。
    """
    rows = conn.execute(
        "SELECT id, ts FROM message WHERE session_id=? AND role='user' ORDER BY id ASC",
        (session_id,),
    ).fetchall()
    n = len(rows)
    if n == 0:
        raise KeyError("会话没有可截断的轮次")
    if not isinstance(from_turn, int) or isinstance(from_turn, bool) \
            or from_turn < 1 or from_turn > n:
        raise ValueError(f"from_turn 必须在 1..{n} 之间，当前 {from_turn}")
    cut = rows[from_turn - 1]
    return {"total_turns": n, "cut_id": cut["id"], "cut_ts": cut["ts"] or ""}


def _truncate_checkpoints(session_id: str, from_turn: int) -> dict:
    """保留 turn < from_turn 的 checkpoint 前缀，并裁剪前缀末态。

    SqliteSaver 的 get_tuple 取该 thread 最新 checkpoint；只删主库消息
    会让旧 checkpoint 里累积的 HumanMessage 与派生状态复活，所以必须
    同时清 checkpoints 与 writes（按 checkpoint_id 连带，避免悬挂写）。
    """
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    ser = JsonPlusSerializer()
    out = {"ckpt_checkpoints": 0, "ckpt_writes": 0, "ckpt_kept": 0,
           "ckpt_kept_turns": [], "ckpt_last_trimmed": 0}
    k = sqlite3.connect(ckpt_db(), timeout=30)
    k.row_factory = sqlite3.Row
    try:
        k.execute("PRAGMA busy_timeout=30000")
        k.execute("BEGIN")
        rows = k.execute(
            "SELECT checkpoint_id, type, checkpoint FROM checkpoints WHERE thread_id=?",
            (session_id,),
        ).fetchall()
        keep: list[tuple[str, dict, int]] = []
        for r in rows:
            try:
                obj = ser.loads_typed((r["type"], r["checkpoint"]))
                cv = obj.get("channel_values", {}) or {}
                t = cv.get("turn")
                if t is None:
                    t = len(cv.get("messages", []) or [])
                if int(t) < from_turn:
                    keep.append((r["checkpoint_id"], obj, int(t)))
            except Exception:  # noqa: BLE001  解析不了的 checkpoint 保守丢弃
                continue
        keep_ids = [x[0] for x in keep]
        if keep_ids:
            ph = ",".join("?" * len(keep_ids))
            out["ckpt_checkpoints"] = _del(
                k, f"DELETE FROM checkpoints WHERE thread_id=? "
                   f"AND checkpoint_id NOT IN ({ph})", (session_id, *keep_ids))
            out["ckpt_writes"] = _del(
                k, f"DELETE FROM writes WHERE thread_id=? "
                   f"AND checkpoint_id NOT IN ({ph})", (session_id, *keep_ids))
        else:
            out["ckpt_checkpoints"] = _del(
                k, "DELETE FROM checkpoints WHERE thread_id=?", (session_id,))
            out["ckpt_writes"] = _del(
                k, "DELETE FROM writes WHERE thread_id=?", (session_id,))
        out["ckpt_kept"] = len(keep_ids)
        out["ckpt_kept_turns"] = sorted({x[2] for x in keep})

        if keep:
            # 前缀里 (turn, checkpoint_id) 最大者即 SqliteSaver 会恢复的末态
            cid, obj, _ = max(keep, key=lambda x: (x[2], x[0]))
            cv = obj.get("channel_values", {}) or {}
            before = len(cv)
            obj["channel_values"] = {
                c: cv[c] for c in CKPT_KEEP_CHANNELS if c in cv}
            names = set(obj["channel_values"])
            if isinstance(obj.get("channel_versions"), dict):
                obj["channel_versions"] = {
                    c: v for c, v in obj["channel_versions"].items() if c in names}
            if isinstance(obj.get("versions_seen"), dict):
                obj["versions_seen"] = {
                    n: {c: v for c, v in sub.items() if c in names}
                    for n, sub in obj["versions_seen"].items() if isinstance(sub, dict)}
            if isinstance(obj.get("updated_channels"), list):
                obj["updated_channels"] = [
                    c for c in obj["updated_channels"] if c in names]
            typ, data = ser.dumps_typed(obj)
            k.execute(
                "UPDATE checkpoints SET type=?, checkpoint=? "
                "WHERE thread_id=? AND checkpoint_id=?",
                (typ, data, session_id, cid))
            out["ckpt_last_trimmed"] = before - len(obj["channel_values"])
        k.commit()
    except Exception:
        k.rollback()
        raise
    finally:
        k.close()
    return out


def preview_turn(session_id: str, from_turn: int) -> dict:
    """尾部截断的 dry-run 预览，不写任何数据。"""
    c = sqlite3.connect(f"file:{main_db()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    try:
        cut = _turn_cutpoint(c, session_id, from_turn)
        floor = _ts_floor(cut["cut_ts"])
        out = {"session_id": session_id, "from_turn": from_turn, **cut,
               "main": {}, "checkpoint": {}}
        out["main"]["message"] = _row_count(
            c, "SELECT 1 FROM message WHERE session_id=? AND id>=?",
            (session_id, cut["cut_id"]))
        for t in ("audit_trace", "risk_flag", "diary_entry"):
            out["main"][t] = _row_count(
                c, f"SELECT 1 FROM {t} WHERE session_id=? AND ts>=?",
                (session_id, floor)) if floor else 0
    finally:
        c.close()
    k = sqlite3.connect(f"file:{ckpt_db()}?mode=ro", uri=True)
    try:
        out["checkpoint"]["checkpoints"] = _row_count(
            k, "SELECT 1 FROM checkpoints WHERE thread_id=?", (session_id,))
        out["checkpoint"]["writes"] = _row_count(
            k, "SELECT 1 FROM writes WHERE thread_id=?", (session_id,))
    finally:
        k.close()
    return out


def erase_turn(session_id: str, from_turn: int, actor: str = "", reason: str = "",
               expected_user_id: str | None = None,
               dry_run: bool = False) -> dict:
    """尾部截断擦除（L2.5）：删除第 from_turn 轮及之后，会话主体保留。

    与 erase_session 的差别：session 行保留（school 不变），只回退轮次与状态。
    from_turn=1 时清空全部轮次，得到「空壳会话」，可继续对话。
    """
    conn = sqlite3.connect(main_db(), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        ensure_log_table(conn)
        sess = conn.execute("SELECT * FROM session WHERE id=?", (session_id,)).fetchone()
        if sess is None:
            return {"ok": True, "already_erased": True, "session_id": session_id,
                    "level": "L2.5", "counts": {}}
        uid = sess["user_id"]
        if expected_user_id is not None and uid != expected_user_id:
            raise PermissionError("无权擦除该会话")
        cut = _turn_cutpoint(conn, session_id, from_turn)
        cut_id, cut_ts = cut["cut_id"], cut["cut_ts"]
        floor = _ts_floor(cut_ts)
        days = sorted({r[0][:10] for r in conn.execute(
            "SELECT ts FROM message WHERE session_id=? AND id>=? AND ts!=''",
            (session_id, cut_id)).fetchall()})
        if dry_run:
            return preview_turn(session_id, from_turn)

        counts: dict[str, int] = {}
        conn.execute("BEGIN")
        try:
            counts["message"] = _del(
                conn, "DELETE FROM message WHERE session_id=? AND id>=?",
                (session_id, cut_id))
            for t in ("audit_trace", "risk_flag", "diary_entry"):
                counts[t] = _del(
                    conn, f"DELETE FROM {t} WHERE session_id=? AND ts>=?",
                    (session_id, floor)) if floor else 0
            # 整会话聚合无逐轮溯源：删掉让引擎下次从空状态重建
            counts["fy_record"] = _del(
                conn, "DELETE FROM fy_record WHERE session_id=?", (session_id,))
            # session 行保留，但末轮派生状态必须重置
            counts["session_reset"] = _del(
                conn, "UPDATE session SET summary='', cbt_stage='none', "
                      "last_risk='none', interrupted=0 WHERE id=?", (session_id,))
            daily = _rebuild_chat_daily(conn, uid, days)
            counts["daily_record_rebuilt"] = daily["rebuilt"]
            counts["daily_record_removed"] = daily["removed"]
            sets = ", ".join(f"{f}='[]'" for f in PROFILE_LIST_FIELDS)
            counts["user_profile_cleared"] = _del(
                conn, f"UPDATE user_profile SET {sets} WHERE user_id=?", (uid,))
            counts["from_turn"] = from_turn
            counts["kept_turns"] = from_turn - 1
            conn.execute(
                "INSERT INTO erasure_log(session_id,user_id,actor,level,reset_state,"
                "profile_policy,counts_json,reason,ts) VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, uid, actor, "L2.5", 1, "clear",
                 json.dumps(counts, ensure_ascii=False), reason[:200], _now()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()

    counts.update(_truncate_checkpoints(session_id, from_turn))
    tf = _purge_trace_files(session_id, from_turn, floor)
    counts["trace_files"] = tf["files"]
    counts["trace_lines_removed"] = tf["lines_removed"]
    counts.update(_purge_memory(session_id, from_turn, floor))

    return {
        "ok": True, "already_erased": False, "session_id": session_id,
        "user_id": uid, "level": "L2.5", "from_turn": from_turn,
        "kept_turns": from_turn - 1, "total_turns": cut["total_turns"],
        "actor": actor, "counts": counts,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="整会话擦除（L2）")
    ap.add_argument("--session", required=True)
    ap.add_argument("--actor", default="cli")
    ap.add_argument("--reason", default="")
    ap.add_argument("--expected-user", default=None, help="归属校验（API 侧由登录身份提供）")
    ap.add_argument("--keep-profile", action="store_true", help="不清空长期画像（L2 不严格）")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.dry_run:
        print(json.dumps(preview(a.session), ensure_ascii=False, indent=2))
        return
    out = erase_session(a.session, actor=a.actor, reason=a.reason,
                        expected_user_id=a.expected_user,
                        profile_policy="keep" if a.keep_profile else "clear")
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
