"""流派 B（fy）独立节点引擎。

按 mindtrace_framework_V1.1 实现：
- N1–N7 是跨轮状态，每轮 invoke 只走一次；生成前由 router 决定本轮节点。
- 条件语法与 protocol.py 相似，但本模块独立实现，不导入 protocol.py。
- 安全分流、风险等级和热线全部由共用图节点提供；D11 永不进入维度选择。
- 配置损坏时回落到基础倾听，不影响流派 A，也不让会话崩溃。
"""
from __future__ import annotations

import copy
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from config import get_settings

MAX_BLOCK_CHARS = 3000
OPS = {">=", ">", "<=", "<", "==", "!=", "in", "not_in"}
NODE_IDS = ("N1", "N2", "N3", "N4", "N5", "N6", "N7")
SIGNAL_KEYS = {
    "user_intent", "consent", "refused", "wants_end", "info_sufficient",
    "gap_value", "burden", "domain_ids", "hypothesis_response",
    "topic_changed", "method_effective", "goal_clear", "repeated_worry",
    "communication_difficulty", "emotion_intensity", "emotion_valence",
    "emotion_arousal", "risk_level", "turn", "fy_node_turns", "rationale",
}
CTX_FIELDS = {
    "emotion.intensity", "emotion.valence", "emotion.arousal", "risk_level",
    "turn", "fy_node_turns", "burden", "domain_count",
}
_CACHE: dict[str, Any] = {}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def empty_record() -> dict[str, Any]:
    """事实 / 假设 / 未知 / 已问维度 / 任务分别保存，互不覆盖。"""
    return {
        "confirmed_facts": [], "hypotheses": [], "unknowns": [],
        "asked_dims": [], "tasks": [], "feedback": [],
        "meta": {"last_offered_packs": [], "consecutive_probes": 0,
                 "last_node": "", "last_pack_id": "", "last_pack_step": 0,
                 "wrapup_done": False},
    }


def normalize_record(raw: Any) -> dict[str, Any]:
    out = empty_record()
    if isinstance(raw, dict):
        for key in ("confirmed_facts", "hypotheses", "unknowns",
                    "asked_dims", "tasks", "feedback"):
            if isinstance(raw.get(key), list):
                out[key] = copy.deepcopy(raw[key])
        if isinstance(raw.get("meta"), dict):
            out["meta"].update(copy.deepcopy(raw["meta"]))
    return out


def default_signals() -> dict[str, Any]:
    """每轮完整刷新，避免 merge_dict reducer 把上一轮信号带进本轮。"""
    return {
        "user_intent": "unclear", "consent": None, "refused": False,
        "wants_end": False, "info_sufficient": False, "gap_value": 0.8,
        "burden": 0.0, "domain_ids": [], "hypothesis_response": "none",
        "topic_changed": False, "method_effective": None, "goal_clear": False,
        "repeated_worry": False, "communication_difficulty": False,
        "emotion_intensity": 0.0, "emotion_valence": 0.0, "emotion_arousal": 0.0,
        "risk_level": 0, "turn": 0, "fy_node_turns": 0, "rationale": "",
    }


def normalize_signals(raw: Any, emotion: dict[str, Any] | None = None,
                      risk_level: int | None = None, turn: int | None = None,
                      node_turns: int | None = None) -> dict[str, Any]:
    sig = default_signals()
    if isinstance(raw, dict):
        for key, val in raw.items():
            if key in SIGNAL_KEYS:
                sig[key] = val
    if emotion:
        for key, src in (("emotion_intensity", "intensity"),
                         ("emotion_valence", "valence"),
                         ("emotion_arousal", "arousal")):
            if src in emotion:
                try:
                    sig[key] = float(emotion.get(src) or 0)
                except (TypeError, ValueError):
                    sig[key] = 0.0
    if risk_level is not None:
        try:
            sig["risk_level"] = int(risk_level)
        except (TypeError, ValueError):
            sig["risk_level"] = 0
    if turn is not None:
        sig["turn"] = int(turn or 0)
    if node_turns is not None:
        sig["fy_node_turns"] = int(node_turns or 0)
    if not isinstance(sig["domain_ids"], list):
        sig["domain_ids"] = []
    try:
        sig["burden"] = max(0.0, min(1.0, float(sig["burden"] or 0)))
    except (TypeError, ValueError):
        sig["burden"] = 0.0
    try:
        sig["gap_value"] = max(0.0, min(1.0, float(sig["gap_value"])))
    except (TypeError, ValueError):
        sig["gap_value"] = 0.8
    return sig


def _condition_value(field: str, sig: dict[str, Any]) -> Any:
    if field.startswith("signals."):
        key = field.split(".", 1)[1]
        if key == "emotion.intensity":
            return sig.get("emotion_intensity")
        if key == "emotion.valence":
            return sig.get("emotion_valence")
        if key == "domain_count":
            return len(sig.get("domain_ids") or [])
        return sig.get(key)
    if field == "emotion.intensity":
        return sig.get("emotion_intensity")
    if field == "emotion.valence":
        return sig.get("emotion_valence")
    if field == "emotion.arousal":
        return sig.get("emotion_arousal")
    if field == "domain_count":
        return len(sig.get("domain_ids") or [])
    return sig.get(field)


def _compare(actual: Any, op: str, expected: Any) -> bool:
    try:
        if op == "in":
            return actual in expected
        if op == "not_in":
            return actual not in expected
        if op == "==":
            return actual == expected
        if op == "!=":
            return actual != expected
        if actual is None:
            return False
        if op == ">=":
            return float(actual) >= float(expected)
        if op == ">":
            return float(actual) > float(expected)
        if op == "<=":
            return float(actual) <= float(expected)
        if op == "<":
            return float(actual) < float(expected)
    except (TypeError, ValueError):
        return False
    return False


def _match(when: Any, sig: dict[str, Any]) -> bool:
    if isinstance(when, list):
        return all(_match(item, sig) for item in when) if when else False
    if not isinstance(when, dict):
        return False
    return _compare(_condition_value(str(when.get("field", "")), sig),
                    str(when.get("op", "")), when.get("value"))


# ------------------------------------------------------------------ 配置加载与校验
def _dir() -> Path:
    return Path(get_settings().fy_dir or str(Path(__file__).resolve().parent))


def _nodes_file() -> str:
    """按路由模式选节点配置：legacy 用改动前原文，保证一键回滚逐字一致。"""
    return ("nodes.balanced.json" if get_settings().fy_route_mode != "legacy"
            else "nodes.json")


def _signature() -> tuple:
    d = _dir()
    files = [d / _nodes_file(), d / "dimensions.json", d / "domains.json"]
    files += sorted((d / "packs").glob("*.json"))
    sig = []
    for p in files:
        try:
            sig.append((p.name, p.stat().st_mtime_ns))
        except OSError:
            continue
    return tuple(sig)


def _read_json(path: Path) -> dict[str, Any]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict):
        raise ValueError(f"{path.name} 根节点必须是对象")
    return obj


def _safe_nodes() -> dict[str, Any]:
    labels = {"N1": "基础倾听", "N2": "初步聚焦", "N3": "选择性追问",
              "N4": "理解核实", "N5": "支持方向", "N6": "支持执行",
              "N7": "反馈收束"}
    return {
        "id": "fy_safe", "version": "0.0.0", "entry": "N1",
        "dimension_exclude": ["D11"],
        "global_style": ["只做基础倾听与共情，不追问、不安排练习。"],
        "global_avoid": ["一口气多问", "自行追问安全细节"],
        "nodes": {
            nid: {"id": nid, "label": label, "goal": "安全基础倾听",
                  "style": ["先共情确认"], "avoid": ["追问"],
                  "rules": {"goto": [], "stay_if": []},
                  "budget": {}, "default_next": "N1"}
            for nid, label in labels.items()
        },
    }


def _validate_bundle(bundle: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    cfg = bundle.get("nodes_cfg") or {}
    nodes = cfg.get("nodes") or {}
    if not isinstance(nodes, dict) or not nodes:
        return ["nodes.json 缺少 nodes"]
    entry = cfg.get("entry")
    if entry not in nodes:
        errors.append("entry 必须是已定义节点")
    for nid in NODE_IDS:
        st = nodes.get(nid)
        if not isinstance(st, dict) or not st.get("label") or not st.get("goal"):
            errors.append(f"{nid} 缺少 label / goal")
            continue
        nxt = st.get("default_next")
        if nxt not in nodes:
            errors.append(f"{nid}.default_next 必须是已定义节点")
        rules = st.get("rules") or {}
        if not isinstance(rules, dict):
            errors.append(f"{nid}.rules 必须是对象")
            continue
        conds = list(rules.get("stay_if") or [])
        for g in rules.get("goto") or []:
            if not isinstance(g, dict) or g.get("to") not in nodes:
                errors.append(f"{nid} 存在非法 goto.to")
            else:
                conds.append(g.get("when"))
        for cond in conds:
            for item in (cond if isinstance(cond, list) else [cond]):
                if not isinstance(item, dict):
                    errors.append(f"{nid} 条件必须是对象")
                    continue
                field, op = str(item.get("field", "")), str(item.get("op", ""))
                allowed = field in CTX_FIELDS or (
                    field.startswith("signals.") and
                    field.split(".", 1)[1] in SIGNAL_KEYS | {"emotion.intensity", "emotion.valence", "domain_count"}
                )
                if not allowed:
                    errors.append(f"{nid} 使用了不允许的信号 {field!r}")
                if op not in OPS:
                    errors.append(f"{nid} 使用了不允许的运算符 {op!r}")

    dims = (bundle.get("dimensions") or {}).get("dimensions") or []
    dim_map = {d.get("id"): d for d in dims if isinstance(d, dict)}
    if "D11" not in dim_map or not dim_map["D11"].get("safety_only"):
        errors.append("dimensions.json 必须把 D11 标为 safety_only")
    if "D11" not in (cfg.get("dimension_exclude") or []):
        errors.append("nodes.json 的 dimension_exclude 必须包含 D11")
    for node in nodes.values():
        if isinstance(node, dict) and "D11" not in ((node.get("select") or {}).get("exclude") or []):
            # N1/N4/N5/N6/N7 不做维度选择，N2/N3 必须显式排除 D11
            if (node.get("select") or {}).get("strategy") in ("domain_gap", "dimension_gap"):
                errors.append("维度选择节点必须排除 D11")

    domains = (bundle.get("domains") or {}).get("domains") or []
    for dom in domains:
        if not isinstance(dom, dict) or not dom.get("id"):
            errors.append("domains.json 存在无 id 的领域")
            continue
        for did in dom.get("dimensions") or []:
            if did not in dim_map or did == "D11":
                errors.append(f"领域 {dom['id']} 引用了非法维度 {did!r}")
    packs = bundle.get("packs") or {}
    if not packs:
        errors.append("packs 目录缺少能力包")
    for pid, pack in packs.items():
        if not isinstance(pack, dict) or not pack.get("steps"):
            errors.append(f"能力包 {pid} 缺少 steps")
    return errors


def load_bundle() -> dict[str, Any]:
    """读取并校验配置；文件变化自动重载，失败回落基础倾听。"""
    sig = _signature()
    if _CACHE.get("sig") == sig and _CACHE.get("data"):
        return copy.deepcopy(_CACHE["data"])
    d = _dir()
    errors: list[str] = []
    bundle: dict[str, Any] = {}
    try:
        bundle = {
            "nodes_cfg": _read_json(d / _nodes_file()),
            "dimensions": _read_json(d / "dimensions.json"),
            "domains": _read_json(d / "domains.json"),
            "packs": {p.stem: _read_json(p)
                      for p in sorted((d / "packs").glob("*.json"))},
        }
        errors = _validate_bundle(bundle)
    except Exception as exc:  # noqa: BLE001 配置异常不影响对话
        errors = [str(exc)]
    if errors:
        bundle = {
            "nodes_cfg": _safe_nodes(),
            "dimensions": {"dimensions": []},
            "domains": {"domains": []},
            "packs": {},
        }
    bundle["valid"] = not errors
    bundle["errors"] = errors
    _CACHE.update({"sig": sig, "data": bundle})
    return copy.deepcopy(bundle)


def config_status() -> dict[str, Any]:
    b = load_bundle()
    cfg = b["nodes_cfg"]
    return {
        "valid": b["valid"], "id": cfg.get("id", ""),
        "version": cfg.get("version", ""), "errors": b["errors"],
        "node_labels": {nid: (cfg["nodes"].get(nid) or {}).get("label", nid)
                        for nid in NODE_IDS},
        "packs": sorted(b["packs"]),
        "default_school": get_settings().default_school,
        "config_dir": str(_dir()),
    }


def node_label(node: str) -> str:
    cfg = load_bundle()["nodes_cfg"]
    return str((cfg["nodes"].get(node) or {}).get("label") or node)


# ------------------------------------------------------------------ 路由
def _recommend_next(cfg: dict[str, Any], node: str, sig: dict[str, Any]) -> str:
    st = cfg["nodes"].get(node) or {}
    rules = st.get("rules") or {}
    for goto in rules.get("goto") or []:
        if isinstance(goto, dict) and _match(goto.get("when"), sig):
            return str(goto.get("to") or node)
    for cond in rules.get("stay_if") or []:
        if _match(cond, sig):
            return node
    return str(st.get("default_next") or cfg.get("entry") or "N1")


def route(prev_node: str, signals: Any, record: Any = None,
          pack_id: str = "") -> dict[str, Any]:
    """生成前路由：确定本轮节点、原因、建议下一节点与倾听标记。"""
    b = load_bundle()
    cfg = b["nodes_cfg"]
    nodes = cfg["nodes"]
    entry = str(cfg.get("entry") or "N1")
    sig = normalize_signals(signals)
    prev = prev_node if prev_node in nodes else entry
    turns = int(sig["fy_node_turns"])
    balanced = get_settings().fy_route_mode != "legacy"

    def result(node: str, reason: str, listening_only: bool = False,
               rule: str = "") -> dict[str, Any]:
        node = node if node in nodes else entry
        return {
            "node": node, "prev_node": prev, "reason": reason,
            "listening_only": listening_only,
            "next_hint": _recommend_next(cfg, node, sig),
            "config_id": cfg.get("id", ""),
            "config_version": cfg.get("version", ""),
            "config_valid": b["valid"],
            "hit_rule": rule, "node_turns": turns,
            "signals": sig,
        }

    if not b["valid"]:
        return result("N1", "配置无效，回落基础倾听", True, "config_invalid")
    if sig["risk_level"] >= 2:
        return result(prev, "已进入共用安全分支，不推进 fy 节点", True, "safety_branch")
    if sig["wants_end"]:
        return result("N7", "用户希望结束，本轮收束", True, "wants_end")
    if sig["refused"]:
        return result("N5", "用户拒绝继续追问，本轮改为倾听", True, "refused")
    if sig["emotion_intensity"] >= 8 and prev not in ("N5", "N6", "N7"):
        return result("N5", "情绪强度较高，停止追问并优先稳定", True, "emotion_high")
    if sig["topic_changed"]:
        return result("N1", "用户主动换话题，重新理解诉求", rule="topic_changed")
    if sig["user_intent"] == "vent" and prev not in ("N6", "N7"):
        return result("N1", "只想倾诉，保持倾听", True, "vent")

    st = nodes.get(prev) or {}
    budget = st.get("budget") or {}
    if prev == "N7" and turns >= int(budget.get("turns_before_restart", 1)):
        return result("N1", "收束完成，等待新诉求", rule="n7_restart")
    if prev == "N3" and turns >= int(budget.get("probes_before_check", 2)):
        return result("N5", "连续追问达到预算，检查体验后再决定", rule="n3_budget")
    if prev == "N1" and sig["user_intent"] == "unclear":
        if not balanced:
            if turns >= int(budget.get("clarify_before_check", 1)):
                return result("N5", "一次澄清后诉求仍不明确，改为倾听", True,
                              "n1_clarify_budget_legacy")
        else:
            # V1.1 §6：停止追问由「信息边际价值 / 交互负担」信号决定，
            # 预算只作防无限追问的上限护栏，不作为临床标准。
            if float(sig["gap_value"]) < 0.5 or float(sig["burden"]) >= 0.7:
                return result("N5", "信息边际价值下降或交互负担升高，改为倾听", True,
                              "n1_stop_by_signal")
            if turns >= int(budget.get("max_clarify_turns", 3)):
                return result("N5", "连续澄清达到上限，收束并保留选择", True,
                              "n1_clarify_budget_cap")
    if prev == "N5" and sig["consent"] is not True and \
            turns >= int(budget.get("offers_before_check", 2)):
        return result("N7", "未取得同意，收束并保留选择", True, "n5_budget")
    if prev == "N6" and turns >= int(budget.get("steps_before_check", 3)):
        return result("N7", "支持步骤达到预算，进入反馈", rule="n6_budget")

    rules = st.get("rules") or {}
    for goto in rules.get("goto") or []:
        if isinstance(goto, dict) and _match(goto.get("when"), sig):
            return result(str(goto.get("to") or prev),
                          str(goto.get("reason") or "命中条件跳转"),
                          rule="config_goto")
    for cond in rules.get("stay_if") or []:
        if _match(cond, sig):
            return result(prev, "命中停留条件，继续使用当前节点",
                          rule="config_stay_if")
    return result(str(st.get("default_next") or entry), "按节点默认后继推进",
                  rule="config_default_next")


# ------------------------------------------------------------------ 维度与能力包
def _domain_ids(sig: dict[str, Any]) -> list[str]:
    out = []
    for item in sig.get("domain_ids") or []:
        if isinstance(item, dict):
            did = str(item.get("id") or "")
            conf = item.get("confidence", 0.5)
            try:
                conf = float(conf)
            except (TypeError, ValueError):
                conf = 0.5
        else:
            did, conf = str(item), 0.5
        if did:
            out.append((did, conf))
    return [did for did, _ in sorted(out, key=lambda x: -x[1])]


def select_dimension(node: str, signals: Any, record: Any) -> dict[str, Any] | None:
    """N3 只选一个高价值缺口：必要性 × 未知程度 × 用户意愿。"""
    if node != "N3":
        return None
    sig = normalize_signals(signals)
    if sig["refused"] or sig["wants_end"] or sig["info_sufficient"]:
        return None
    b = load_bundle()
    dim_map = {d.get("id"): d for d in b["dimensions"].get("dimensions", [])
               if isinstance(d, dict)}
    domain_map = {d.get("id"): d for d in b["domains"].get("domains", [])
                  if isinstance(d, dict)}
    rec = normalize_record(record)
    confirmed = {str(f.get("dimension") or "") for f in rec["confirmed_facts"]
                 if isinstance(f, dict)}
    turn = int(sig["turn"])
    recent_asked = {str(a.get("dimension") or "") for a in rec["asked_dims"]
                    if isinstance(a, dict) and int(a.get("turn") or 0) >= turn - 1}
    unknown_dims = {str(u.get("dimension") or "") for u in rec["unknowns"]
                    if isinstance(u, dict)}

    priority: list[str] = []
    for did in _domain_ids(sig):
        for dim in (domain_map.get(did) or {}).get("dimensions") or []:
            if dim not in priority:
                priority.append(dim)
    for dim in ("D02", "D01", "D03", "D09", "D10", "D05", "D06", "D08", "D04", "D07"):
        if dim not in priority:
            priority.append(dim)

    best: tuple[float, dict[str, Any]] | None = None
    for idx, did in enumerate(priority):
        d = dim_map.get(did)
        if not d or did in confirmed or did == "D11" or d.get("safety_only"):
            continue
        try:
            base = float(d.get("priority") or 5) / 10.0
        except (TypeError, ValueError):
            base = 0.5
        domain_bonus = 0.3 * (1.0 - idx / max(1, len(priority))) if idx < 10 else 0.0
        unknown = 1.0
        if did in recent_asked:
            unknown *= 0.2
        if did in unknown_dims:
            unknown += 0.15
        willingness = 1.0 - float(sig["burden"])
        score = (base + domain_bonus) * unknown * max(0.0, willingness)
        if best is None or score > best[0]:
            best = (score, {
                "id": did, "label": str(d.get("label") or did),
                "question": str(d.get("question") or ""),
                "reason_code": f"dimension_gap:{did}:score={score:.2f}",
                "score": round(score, 3),
            })
    if best is None or best[0] < 0.2 or float(sig["gap_value"]) < 0.35:
        return None
    return best[1]


def allowed_packs(signals: Any) -> list[str]:
    b = load_bundle()
    packs = b["packs"]
    sig = normalize_signals(signals)
    if sig["wants_end"] or sig["refused"] or sig["user_intent"] in ("vent", "unclear"):
        ids = ["listen_empathy"]
    else:
        ids: list[str] = []
        if sig["emotion_intensity"] >= 7:
            ids.append("stabilize")
        if sig["repeated_worry"] and sig["info_sufficient"]:
            ids.append("thought_problem_sort")
        if sig["goal_clear"]:
            ids.append("small_action")
        if sig["communication_difficulty"]:
            ids.append("communication_support")
        ids.append("listen_empathy")
    out = [p for p in ids if p in packs]
    return out[:2]


def select_pack(node: str, signals: Any, record: Any,
                pack_id: str = "") -> dict[str, Any] | None:
    if node != "N6":
        return None
    b = load_bundle()
    allowed = allowed_packs(signals)
    rec = normalize_record(record)
    offered = (rec["meta"].get("last_offered_packs") or [])
    chosen = ""
    if pack_id in allowed:
        chosen = pack_id
    else:
        for pid in [*offered, *allowed]:
            if pid in allowed and pid in b["packs"]:
                chosen = pid
                break
    return dict(b["packs"][chosen]) if chosen in b["packs"] else None


# ------------------------------------------------------------------ 提示块与记录
def selected_action(node: str, route_meta: dict[str, Any]) -> str:
    if route_meta.get("listening_only"):
        return "empathy" if node != "N7" else "wrapup"
    return {
        "N1": "clarify", "N2": "clarify", "N3": "probe", "N4": "verify",
        "N5": "clarify", "N6": "pack", "N7": "wrapup",
    }.get(node, "empathy")


def node_block(route_meta: dict[str, Any], dimension: dict[str, Any] | None,
               pack: dict[str, Any] | None, record: Any) -> str:
    """生成前追加到 system 的节点块；中/高风险分支不会调用本函数。"""
    b = load_bundle()
    cfg = b["nodes_cfg"]
    node = route_meta["node"]
    st = cfg["nodes"].get(node) or {}
    rec = normalize_record(record)
    known_dims = sorted({str(f.get("dimension") or "") for f in rec["confirmed_facts"]
                         if isinstance(f, dict) and f.get("dimension")})
    lines = [
        "## 本次 fy 节点（仅适用于低/无风险常规会谈）",
        f"方案：{cfg.get('id','')} v{cfg.get('version','')}",
        f"节点 id：{node}｜{st.get('label', node)}",
        f"本轮会谈目标：{st.get('goal', '基础倾听')}",
        f"本轮主动作：{selected_action(node, route_meta)}",
        f"上一节点：{route_meta.get('prev_node','')}｜生成前决策原因：{route_meta.get('reason','')}",
    ]
    if dimension:
        lines += [
            f"选中维度：{dimension['id']}",
            f"维度名称：{dimension.get('label','')}",
            f"只问这一个问题：{dimension.get('question','')}",
        ]
    elif node == "N3":
        lines.append("选中维度：无；本轮不再追问，只简短承接。")
    if node == "N5":
        lines.append("本轮允许的能力包选项：" + "、".join(allowed_packs(route_meta["signals"])))
        lines.append("只提供有限选项并征求同意，不在本轮直接执行练习。")
    if pack:
        lines += [f"能力包：{pack.get('id','')}（{pack.get('label','')}）",
                  "本轮只推进一个步骤："]
        lines.append(f"- {str((pack.get('steps') or ['先倾听'])[0])}")
    elif node == "N6":
        lines.append("没有匹配的能力包；本轮回退基础倾听 / 澄清，不编造操作步骤。")
    if route_meta.get("listening_only"):
        if "只想倾诉" in str(route_meta.get("reason", "")):
            lines.append("用户只想倾诉：本轮不追问，先共情并留出空间。")
        else:
            lines.append("用户已拒绝或希望结束：本轮不追问，先共情或收束，明确尊重。")
    lines.append("已确认且未过时的维度：" + ("、".join(known_dims) if known_dims else "无"))
    lines.append("话术要求：" + "；".join(st.get("style") or []) + "；" +
                 "；".join(cfg.get("global_style") or []))
    lines.append("本轮避免：" + "；".join(st.get("avoid") or []) + "；" +
                 "；".join(cfg.get("global_avoid") or []))
    lines += [
        "一轮最多一个主问题；不重复已确认信息；不诊断、不贴标签、不推断病因。",
        "D11（需核实风险）由共用安全分支处理，本节点不得自行追问安全细节。",
        "不输出节点名、维度编号、假设、未知项或任何内部标记；只给自然的回复文本。",
        "以上节点块不改变风险判定与危机处理；出现高风险时按系统红线执行。",
    ]
    return "\n".join(lines)[:MAX_BLOCK_CHARS]


def _norm_text(x: Any) -> str:
    return re.sub(r"\s+", "", str(x or "")).strip()


def _evidence_ok(evidence: str, user_text: str) -> bool:
    e, u = _norm_text(evidence), _norm_text(user_text)
    return bool(e and u and (e in u or u in e))


def apply_memory_patch(record: Any, patch: Any, user_text: str,
                       turn: int) -> tuple[dict[str, Any], dict[str, Any]]:
    """只接受有本轮来源证据的新事实；冲突并存，假设与事实不互相覆盖。"""
    rec = normalize_record(record)
    raw = patch if isinstance(patch, dict) else {}
    clean: dict[str, Any] = {k: [] for k in
                             ("confirmed_facts", "hypotheses", "unknowns",
                              "asked_dims", "tasks", "feedback")}
    existing_facts = {(str(f.get("dimension") or ""), _norm_text(f.get("text")))
                      for f in rec["confirmed_facts"] if isinstance(f, dict)}

    for item in raw.get("confirmed_facts") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or item.get("content") or "").strip()
        dim = str(item.get("dimension") or item.get("dim") or "")
        evidence = str(item.get("evidence") or text)
        source = str(item.get("source") or "user")
        ok = (_evidence_ok(evidence, user_text) or
              (source == "user_confirmed" and bool(item.get("confirmed_by_user"))))
        if not text or not ok:
            rec["unknowns"].append({
                "dimension": dim, "reason": "缺少本轮来源证据，未写入已确认事实",
                "source_turn": turn, "created_at": _now(),
            })
            clean["unknowns"].append(rec["unknowns"][-1])
            continue
        if (dim, _norm_text(text)) in existing_facts:
            continue
        fact = {
            "id": f"f{turn}-{len(rec['confirmed_facts']) + 1}",
            "dimension": dim, "text": text, "evidence": evidence,
            "source": source, "source_turn": int(item.get("source_turn") or turn),
            "created_at": _now(), "status": "confirmed",
        }
        rec["confirmed_facts"].append(fact)
        existing_facts.add((dim, _norm_text(text)))
        clean["confirmed_facts"].append(fact)

    for item in raw.get("hypotheses") or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        status = str(item.get("status") or "pending")
        if status not in ("pending", "confirmed", "corrected", "rejected"):
            status = "pending"
        hyp = {"id": f"h{turn}-{len(rec['hypotheses']) + 1}",
               "text": text, "dimension": str(item.get("dimension") or ""),
               "status": status, "source_turn": turn, "created_at": _now()}
        rec["hypotheses"].append(hyp)
        clean["hypotheses"].append(hyp)

    for item in raw.get("unknowns") or []:
        if isinstance(item, dict):
            unk = {"dimension": str(item.get("dimension") or ""),
                   "reason": str(item.get("reason") or "仍待确认"),
                   "source_turn": turn, "created_at": _now()}
        elif isinstance(item, str) and item.strip():
            unk = {"dimension": "", "reason": item.strip(),
                   "source_turn": turn, "created_at": _now()}
        else:
            continue
        rec["unknowns"].append(unk)
        clean["unknowns"].append(unk)

    asked_seen = {(str(a.get("dimension") or ""), int(a.get("turn") or 0))
                  for a in rec["asked_dims"] if isinstance(a, dict)}
    for item in raw.get("asked_dims") or []:
        if isinstance(item, str):
            item = {"dimension": item}
        if not isinstance(item, dict):
            continue
        dim = str(item.get("dimension") or "")
        if not dim or dim == "D11" or (dim, turn) in asked_seen:
            continue
        asked = {"dimension": dim, "turn": turn,
                 "question": str(item.get("question") or ""),
                 "confirmed": bool(item.get("confirmed"))}
        rec["asked_dims"].append(asked)
        asked_seen.add((dim, turn))
        clean["asked_dims"].append(asked)

    for item in raw.get("tasks") or []:
        if not isinstance(item, dict):
            continue
        task = {"pack_id": str(item.get("pack_id") or ""),
                "step": int(item.get("step") or 0),
                "status": str(item.get("status") or "active"),
                "source_turn": turn, "created_at": _now()}
        rec["tasks"].append(task)
        clean["tasks"].append(task)

    for item in raw.get("feedback") or []:
        if isinstance(item, dict):
            text = str(item.get("text") or "")
        else:
            text = str(item or "")
        if not text.strip():
            continue
        fb = {"text": text.strip(), "kind": "subjective_experience",
              "source_turn": turn, "created_at": _now()}
        rec["feedback"].append(fb)
        clean["feedback"].append(fb)

    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    if isinstance(meta.get("last_offered_packs"), list):
        rec["meta"]["last_offered_packs"] = [str(x) for x in meta["last_offered_packs"]][:2]
    if meta.get("last_node"):
        rec["meta"]["last_node"] = str(meta["last_node"])
    if meta.get("last_pack_id"):
        rec["meta"]["last_pack_id"] = str(meta["last_pack_id"])
    if "last_pack_step" in meta:
        try:
            rec["meta"]["last_pack_step"] = int(meta["last_pack_step"] or 0)
        except (TypeError, ValueError):
            pass
    if meta.get("wrapup_done") is not None:
        rec["meta"]["wrapup_done"] = bool(meta.get("wrapup_done"))
    recent = [a.get("dimension") for a in rec["asked_dims"][-3:]
              if isinstance(a, dict)]
    rec["meta"]["consecutive_probes"] = len([x for x in recent if x])
    return rec, clean


def validate_all() -> dict[str, Any]:
    """供测试与诊断使用：返回配置状态与一份最小路由的自检结果。"""
    b = load_bundle()
    probe = route("N1", {"user_intent": "vent", "refused": False})
    return {"status": config_status(), "valid": b["valid"],
            "probe_node": probe["node"], "probe_next": probe["next_hint"]}
