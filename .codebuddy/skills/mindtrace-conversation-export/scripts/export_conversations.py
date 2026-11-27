#!/usr/bin/env python3
"""按固定格式导出 MindTrace 对话记录（只读，不写数据库、不调用 LLM、不引入人工标注）。

输出结构：顶层 list[list[dict]]；每个内层 list 是一次完整会话；
每个 dict 是一条发言/回复，含 15 个顶层字段，详见 references/FIELD_REFERENCE.md。

用法示例：
  # 全部会话，打印到标准输出
  python3 export_conversations.py

  # 部分会话：指定用户 / 会话 / 时间范围，写入文件
  python3 export_conversations.py --user u_test_1 --since 2026-11-27 -o /tmp/part.json

  # 数据不在默认位置
  python3 export_conversations.py --data-dir /path/to/thu_agent/data -o /tmp/all.json

  # 环境没有 langgraph/ormsgpack 时跳过 checkpoint（generated_reply 等字段降级为 null）
  python3 export_conversations.py --no-checkpoints
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import os
import pathlib
import re
import sqlite3
import sys

SIM_RE = re.compile(r"\[SIM\]\s*style=(\w+)\s+severity=(\d+)\s+seed=(\d+)")
SIM_CN_RE = re.compile(r"风格为(\w+)（[^）]*），严重程度为(\d+)级，种子号为(\d+)")
TRUNC_RE = re.compile(r"…\(\d+字\)$")
RISK_RE = re.compile(r"risk_level=(\d+)")
ORIGINAL_KEYS = ("time", "role", "username", "risk", "emotion", "content",
                 "meta", "session_id", "user_id", "message_id")


def default_data_dir() -> pathlib.Path:
    """从脚本位置向上寻找仓库内的 data/，否则使用服务器部署路径。

    脚本可能位于 <repo>/skills/<name>/scripts/ 或
    <repo>/.codebuddy/skills/<name>/scripts/，故不写死父级层数。
    """
    for parent in pathlib.Path(__file__).resolve().parents:
        p = parent / "data"
        if (p / "mindtrace.db").exists():
            return p
    env = os.environ.get("MINDTRACE_DATA_DIR")
    return pathlib.Path(env) if env else pathlib.Path("/root/apps/thu_agent/data")


def ro(path: pathlib.Path) -> sqlite3.Connection:
    """只读连接；必须用 mode=ro 打开主库，SQLite 才会同时读取 -wal 中的新数据。"""
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA query_only=ON")
    return c


def jload(raw, default=None):
    if raw is None or raw == "":
        return {} if default is None else default
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw": str(raw)}


def jsonable(v):
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [jsonable(x) for x in v]
    d = getattr(v, "__dict__", None)
    if isinstance(d, dict):
        return {str(k): jsonable(x) for k, x in d.items() if not k.startswith("_")}
    return str(v)


def strip_keys(o):
    return {k: jsonable(v) for k, v in o.items() if k not in ("_file", "_line")}


def first(lst, key):
    for e in lst or []:
        if e.get(key):
            return e[key]
    return None


def compact_graph(evts):
    return [{"from": e.get("from"), "to": e.get("to"),
             "condition": e.get("condition")} for e in evts]


def engine_path(transitions):
    dest = [x.get("to") for x in transitions]
    if "crisis" in dest:
        return "crisis"
    if "moderate" in dest:
        return "moderate"
    if "fy" in dest or any(d in dest for d in ("fy_assess", "fy_router", "fy_respond")):
        return "fy"
    if "cbt" in dest:
        return "cbt"
    if "school_gate" in dest:
        return "school_gate_only"
    return "unknown" if dest else "no_trace"


def norm_trace_text(t):
    """turn.start 的长文本被截断为 120 字并追加 …(N字)，匹配时去掉后缀。"""
    return TRUNC_RE.sub("", t or "")


def find_sim(texts):
    for text in texts:
        m = SIM_RE.search(text or "")
        if m:
            return m.group(1), int(m.group(2)), m.group(3)
        m = SIM_CN_RE.search(text or "")
        if m:
            return m.group(1), int(m.group(2)), m.group(3)
    return None


def load_checkpoints(path, sids, enabled=True):
    """解码 LangGraph checkpoint，取每个 thread+turn 的最终状态。失败时静默降级。"""
    states, rolling = {}, collections.defaultdict(list)
    if not enabled or not path.exists():
        return states, rolling, "skipped"
    try:
        from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
        serde = JsonPlusSerializer()
        con = ro(path)
    except Exception as e:
        return states, rolling, f"unavailable: {e}"
    decoded = 0
    best = {}
    try:
        for sid in sids:
            for r in con.execute(
                    "select * from checkpoints where thread_id=? order by rowid", (sid,)):
                try:
                    meta = jload(bytes(r["metadata"]).decode("utf-8", "replace"), {})
                    cv = serde.loads_typed(
                        (r["type"], bytes(r["checkpoint"]))).get("channel_values", {})
                except Exception:
                    continue
                decoded += 1
                if isinstance(cv.get("rolling_summary"), str) and cv["rolling_summary"]:
                    rolling[sid].append(cv["rolling_summary"])
                t = cv.get("turn")
                if isinstance(t, int) and t >= 1:
                    step = meta.get("step", -1)
                    if (sid, t) not in best or step > best[(sid, t)][0]:
                        best[(sid, t)] = (step, cv)
    finally:
        con.close()
    for (sid, t), (_, cv) in best.items():
        states[(sid, t)] = {k: jsonable(v) for k, v in cv.items()}
    return states, rolling, f"decoded {decoded} checkpoints, {len(states)} turn snapshots"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=pathlib.Path, default=None,
                    help="数据目录（含 mindtrace.db / checkpoints.sqlite / traces/）")
    ap.add_argument("--db", type=pathlib.Path, help="覆盖 mindtrace.db 路径")
    ap.add_argument("--checkpoints", type=pathlib.Path, help="覆盖 checkpoints.sqlite 路径")
    ap.add_argument("--traces", type=pathlib.Path, help="覆盖 traces/ 目录")
    ap.add_argument("-o", "--output", metavar="FILE", help="写入文件；不传则打印到标准输出")
    ap.add_argument("--user", action="append", default=[], metavar="USER_ID",
                    help="只导出指定 user_id（可重复）")
    ap.add_argument("--session", action="append", default=[], metavar="SESSION_ID",
                    help="只导出指定会话（可重复）")
    ap.add_argument("--since", metavar="DATE", help="只导出 started_at >= 该值（YYYY-MM-DD 或 ISO）")
    ap.add_argument("--until", metavar="DATE", help="只导出 started_at <= 该值（YYYY-MM-DD 或 ISO）")
    ap.add_argument("--limit", type=int, metavar="N", help="最多导出 N 个会话")
    ap.add_argument("--roles", choices=("all", "user", "agent"), default="all",
                    help="按角色裁剪消息；默认 all（保持完整对话）")
    ap.add_argument("--sim-user", action="append", default=[], metavar="USER_ID",
                    help="追加视为模拟账号的 user_id（默认含 u_sim_fy_20261127）")
    ap.add_argument("--no-checkpoints", action="store_true", help="跳过 checkpoint 解码")
    ap.add_argument("--indent", type=int, default=2, help="JSON 缩进，0 表示紧凑输出")
    args = ap.parse_args()

    data = args.data_dir or default_data_dir()
    db = args.db or data / "mindtrace.db"
    ck = args.checkpoints or data / "checkpoints.sqlite"
    tr = args.traces or data / "traces"
    if not db.exists():
        print(f"数据库不存在：{db}", file=sys.stderr)
        return 2

    con = ro(db)
    sessions = [dict(r) for r in con.execute(
        "select * from session order by started_at asc, id asc")]
    users_filter = set(args.user)
    sess_filter = set(args.session)
    sim_users = {"u_sim_fy_20261127", *args.sim_user}

    def since_ok(s):
        if not args.since:
            return True
        return s["started_at"][:max(len(args.since), 10)] >= args.since
    def until_ok(s):
        if not args.until:
            return True
        v = args.until
        # 日期形式按当天结束比较
        limit = v + "T23:59:59" if len(v) == 10 else v
        return s["started_at"] <= limit

    sessions = [s for s in sessions
                if (not users_filter or s["user_id"] in users_filter)
                and (not sess_filter or s["id"] in sess_filter)
                and since_ok(s) and until_ok(s)]
    if args.limit:
        sessions = sessions[:args.limit]
    sids = [s["id"] for s in sessions]

    messages = [dict(r) for r in con.execute("select * from message order by id asc")]
    msgs_by_sid = collections.defaultdict(list)
    for m in messages:
        if m["session_id"] in set(sids):
            msgs_by_sid[m["session_id"]].append(m)
    audit = {r["id"]: dict(r) for r in con.execute("select * from audit_trace")}
    app_users = {r["username"]: dict(r) for r in con.execute("select * from app_user")}
    tokens = collections.defaultdict(list)
    for r in con.execute("select * from auth_token"):
        tokens[r["user_id"]].append(dict(r))
    username_of = {"u_" + u: u for u in app_users}
    for uid, rows in tokens.items():
        username_of.setdefault(uid, rows[0]["username"])

    def uname(uid):
        if not uid:
            return ""
        if uid in username_of:
            return username_of[uid]
        return uid[2:] if uid.startswith("u_") else uid

    # ---- 轨迹 ----
    by_sid = collections.defaultdict(list)
    by_sid_turn = collections.defaultdict(list)
    for p in sorted(tr.glob("*.jsonl")):
        for i, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            try:
                o = json.loads(ln)
            except Exception:
                continue
            o["_file"], o["_line"] = p.name, i
            sid = o.get("session_id", "")
            by_sid[sid].append(o)
            t = o.get("turn")
            if isinstance(t, int) and t >= 1:
                by_sid_turn[(sid, t)].append(o)

    def ev(sid, kind, turn):
        return [strip_keys(o) for o in by_sid_turn.get((sid, turn), [])
                if o.get("kind") == kind]

    def one(sid, kind, turn):
        e = ev(sid, kind, turn)
        return e[-1] if e else None

    # ---- checkpoint（可选） ----
    states, rolling, ck_msg = load_checkpoints(ck, sids, not args.no_checkpoints)

    # ---- 会话级信息 ----
    session_meta = {}
    for s in sessions:
        sid = s["id"]
        sim = find_sim([s.get("summary") or ""] + rolling.get(sid, []))
        if sim:
            kind = "simulated_patient_agent"
        elif s["user_id"] in sim_users:
            kind = "simulated_patient_agent"
        else:
            kind = "registered_user"
        session_meta[sid] = {"source": {"kind": kind, "sim": sim}}

    # ---- 轮次对齐 ----
    alignment = {}
    for s in sessions:
        sid = s["id"]
        starts = [o for o in by_sid.get(sid, []) if o.get("kind") == "turn.start"]
        real = [o for o in starts if o.get("text") != "(resume)"]
        users = [m for m in msgs_by_sid[sid] if m["role"] == "user"]
        mapping, used = {}, set()
        for i, m in enumerate(users, 1):
            hit = None
            for j, o in enumerate(real):
                if j in used:
                    continue
                pfx = norm_trace_text(o.get("text"))
                if pfx and (m["content"] == pfx or m["content"].startswith(pfx)):
                    hit, used = o["turn"], (used | {j})
                    break
            if hit is None:
                j = min(i - 1, len(real) - 1)
                if j >= 0 and j not in used:
                    hit, used = real[j]["turn"], (used | {j})
            mapping[m["id"]] = (i, hit if hit is not None else i)
        last = None
        for m in msgs_by_sid[sid]:
            if m["role"] == "user":
                last = mapping[m["id"]]
            else:
                mapping[m["id"]] = last if last else (None, None)
        alignment[sid] = mapping

    # ---- 组装 ----
    result = []
    for s in sessions:
        sid = s["id"]
        sm = session_meta[sid]
        mapping = alignment[sid]
        turn_reply = collections.defaultdict(bool)
        for m in msgs_by_sid[sid]:
            if m["role"] == "assistant":
                turn_reply[mapping[m["id"]][0]] = True

        dialog = []
        for m in msgs_by_sid[sid]:
            if args.roles != "all":
                want = "assistant" if args.roles == "agent" else "user"
                if m["role"] != want:
                    continue
            mid = m["id"]
            ti, tt = mapping[mid]
            a = audit.get(mid, {})
            st = states.get((sid, tt), {}) if tt is not None else {}
            route = st.get("fy_route") or {}
            fyo = st.get("fy_output") or {}
            node_ev = ev(sid, "fy.node", tt)
            out_ev = ev(sid, "fy.output", tt)
            graph_ev = ev(sid, "graph.transition", tt)
            rf = one(sid, "risk.final", tt) or {}
            ef = one(sid, "emotion.fused", tt) or {}
            te = one(sid, "turn.end", tt) or {}

            item = {
                "time": m["ts"],
                "role": "agent" if m["role"] == "assistant" else m["role"],
                "username": uname(s["user_id"]),
                "risk": m["risk_level"],
                "emotion": m["emotion"],
                "content": m["content"],
                "meta": jload(m["meta"]),
                "session_id": sid,
                "user_id": s["user_id"],
                "message_id": mid,
                "turn_index": ti,
            }
            sim = sm["source"]["sim"]
            item["source"] = {
                "kind": sm["source"]["kind"],
                "style": sim[0] if sim else None,
                "severity": sim[1] if sim else None,
                "seed": sim[2] if sim else None,
            }
            evidence = []
            for e in ev(sid, "risk.channel", tt):
                v = (e.get("evidence") or "").strip()
                if v and v not in evidence:
                    evidence.append(v)
            for v in st.get("risk_evidence") or []:
                v = str(v).strip()
                if v and v not in evidence:
                    evidence.append(v)
            audit_risk = None
            m2 = RISK_RE.search(str(a.get("output") or ""))
            if m2:
                audit_risk = int(m2.group(1))
            item["judgment"] = {
                "risk_level": rf.get("level"),
                "risk_prev": rf.get("prev_level"),
                "risk_channels": rf.get("channels"),
                "risk_evidence": evidence[:8],
                "emotion": {"label": ef.get("label"), "valence": ef.get("valence"),
                            "arousal": ef.get("arousal"), "confidence": ef.get("confidence")},
                "audit_risk_level": audit_risk,
                "crisis": st.get("crisis_mode") if st else te.get("crisis"),
                "interrupt_reason": st.get("interrupt_reason"),
            }
            item["engine"] = {
                "school": st.get("school") or s["school"],
                "path": engine_path(graph_ev),
                "fy_executed": bool(out_ev),
                "node": st.get("fy_node") or first(node_ev, "to"),
                "prev_node": st.get("fy_prev_node") or first(node_ev, "from"),
                "node_reason": route.get("reason") or first(node_ev, "reason"),
                "action": fyo.get("selected_action") or first(out_ev, "selected_action"),
                "dimension": fyo.get("selected_dimension") or first(out_ev, "selected_dimension") or None,
                "pack": st.get("pack_id") or first(out_ev, "pack_id") or None,
                "config_version": first(node_ev, "config_version") or route.get("config_version"),
                "graph": compact_graph(graph_ev),
                "cbt_stage": st.get("cbt_stage") or s["cbt_stage"],
            }
            persisted = turn_reply[ti]
            item["outcome"] = {
                "reply_persisted": persisted,
                "latency_ms": te.get("latency_ms"),
                "reply_len": te.get("reply_len"),
                "degraded": te.get("degraded"),
                "generated_reply": (st.get("reply") if not persisted else None),
            }
            dialog.append(item)

        # audit_risk_level 仅用户消息带值，按轮次补齐到同轮 agent 消息
        per_turn = {}
        for x in dialog:
            if x["judgment"]["audit_risk_level"] is not None:
                per_turn[x["turn_index"]] = x["judgment"]["audit_risk_level"]
        for x in dialog:
            if x["judgment"]["audit_risk_level"] is None:
                x["judgment"]["audit_risk_level"] = per_turn.get(x["turn_index"])
        if dialog:
            result.append(dialog)

    # ---- 校验 ----
    flat = [x for d in result for x in d]
    assert all(set(x) == set(ORIGINAL_KEYS) | {
        "turn_index", "source", "judgment", "engine", "outcome"} for x in flat)
    assert len({x["message_id"] for x in flat}) == len(flat)
    text = json.dumps(result, ensure_ascii=False, indent=args.indent if args.indent else None)
    if args.output:
        pathlib.Path(args.output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text + "\n")
    print(f"[export] sessions={len(result)} messages={len(flat)} "
          f"checkpoints={ck_msg} output={args.output or 'stdout'}", file=sys.stderr)
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
