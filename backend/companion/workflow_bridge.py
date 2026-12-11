"""陪伴会话与主链会谈进度判定的旁路对齐。

背景：`/api/companion/{cmp_*}/turn` 走 `companion.engine.respond()`，与
`graph.run_turn` 是两套独立引擎。陪伴会话历史上只有 `phase.transition`
事件，而 `WorkflowProgress` 严格按 session_id 过滤 `fy.node` /
`protocol.decision` / `cbt.stage`，所以陪伴页拿不到任何阶段轨迹。

本模块不改陪伴的回复引擎、Phase 状态机、风险口径与落库链，只在每轮
「生成回复之前」旁路执行一次与主链**同口径**的会谈进度判定：

* fy  ：`graph.FY_ASSESS_SYS_*` + `FyAssessment` → `fy_engine.normalize_signals/route`
        → `fy.node` 事件 → `fy_engine.node_block()` 注入陪伴 system prompt
* cbt ：`protocol.decide_next()`（纯函数，零额外 LLM 调用）
        → `cbt.stage` / `protocol.decision` 事件 → `protocol.stage_block()` 注入

如实说明两处不完美对齐（不伪造）：
1. 陪伴的情绪强度来自 `companion/llm_emotion.py` 的 LLM 情绪输出，它与回复
   是同一次调用，因此本轮判定只能用**上一轮**的 intensity；事件用
   `intensity_source` 标注，首轮为默认值。
2. 陪伴没有 `fy_respond_node` 的 memory_patch，`fy_record` 只累积
   `asked_dims`，不伪造 confirmed_facts。

开关：`MINDTRACE_COMPANION_FY=0` 完全关闭，陪伴侧逐字回到旧行为。
"""
from __future__ import annotations

from config import get_settings
from fy import engine as fy_engine
import tracer

# 陪伴 _detect_risk 的 3 档 → 主链 final_level 的 5 档数值。
# 与 companion/engine.py respond() 里的 _LVL2NUM 同口径。
_RISK_NUM = {"none": 0, "watch": 1, "high": 3}


def enabled() -> bool:
    return bool(get_settings().companion_fy)


def _assess_prompt(st, text: str) -> str:
    """与 graph.fy_assess_node 的 user_prompt 逐字同口径。"""
    rec = fy_engine.normalize_record(st.fy_record)
    facts = [f"{f.get('dimension', '')}:{f.get('text', '')}"
             for f in rec["confirmed_facts"][-5:] if isinstance(f, dict)]
    asked = [f"{a.get('dimension', '')}@{a.get('turn', '')}"
             for a in rec["asked_dims"][-5:] if isinstance(a, dict)]
    return (
        f"当前节点：{st.fy_node}\n"
        f"已确认事实：{'；'.join(facts) or '无'}\n"
        f"近期已问维度：{'；'.join(asked) or '无'}\n"
        f"能力包：{st.pack_id or '无'}，步骤 {st.pack_step}\n"
        f"用户本轮表达：{text}"
    )


def _fy(st, text: str, fused: dict, risk_num: int, turn: int,
        intensity: float, intensity_source: str) -> dict:
    from graph import (FY_ASSESS_SYS_BALANCED, FY_ASSESS_SYS_LEGACY,
                       _fy_hard_signals)
    from llm import structured
    from models import FyAssessment

    if risk_num >= 2:
        # 与主链一致：高/中风险不经过 fy_router，也不做探索性信号评估。
        # 写一条 safety_branch 事件解释「为什么没推进」，且零额外 LLM 调用。
        tracer.log(
            "fy.node", f"节点 {st.fy_node or '入口'} 保持（共用安全分支）",
            session_id=st.session_id, turn=turn, school="fy",
            **{"from": st.fy_node, "to": st.fy_node},
            next_hint="", reason="已进入共用安全分支，不推进 fy 节点",
            config_version="", hit_rule="safety_branch",
            node_turns=st.fy_node_turns, bridge="companion",
            intensity_source=intensity_source)
        return {
            "fy_node": st.fy_node, "fy_prev_node": st.fy_node,
            "hit_rule": "safety_branch",
            "node_reason": "已进入共用安全分支，不推进 fy 节点",
            "next_hint": "", "block": "", "safety_paused": True,
        }

    s = get_settings()
    try:
        assess_sys = (FY_ASSESS_SYS_BALANCED if s.fy_info_mode == "balanced"
                      else FY_ASSESS_SYS_LEGACY)
        assessment = structured(FyAssessment, assess_sys,
                                _assess_prompt(st, text), thinking=False)
    except Exception:  # noqa: BLE001  评估失败时用保守信号，不臆测
        assessment = FyAssessment()

    sig = assessment.model_dump()
    refused, wants_end = _fy_hard_signals(text)
    if refused:
        sig.update({"refused": True, "wants_end": wants_end, "consent": False,
                    "info_sufficient": True, "gap_value": 0.0,
                    "user_intent": "vent"})
    elif wants_end:
        sig["wants_end"] = True

    sig = fy_engine.normalize_signals(
        sig,
        emotion={"intensity": intensity,
                 "valence": float(fused.get("valence") or 0),
                 "arousal": float(fused.get("arousal") or 0)},
        risk_level=risk_num, turn=turn, node_turns=st.fy_node_turns)
    rec = fy_engine.normalize_record(st.fy_record)
    route = fy_engine.route(st.fy_node, sig, rec, st.pack_id)
    node = route["node"]
    prev = st.fy_node
    turns = st.fy_node_turns + 1 if node == prev else 1

    tracer.log(
        "fy.node", f"节点 {prev or '入口'} → {node}（{route['reason']}）",
        session_id=st.session_id, turn=turn, school="fy",
        **{"from": prev, "to": node},
        next_hint=route["next_hint"], reason=route["reason"],
        config_version=route["config_version"],
        info_sufficient=bool(sig.get("info_sufficient")),
        gap_value=float(sig.get("gap_value") or 0),
        user_intent=str(sig.get("user_intent") or ""),
        hit_rule=str(route.get("hit_rule") or ""),
        node_turns=int(route.get("node_turns") or 0),
        bridge="companion", intensity_source=intensity_source)

    dimension = fy_engine.select_dimension(node, sig, rec)
    pack = fy_engine.select_pack(node, sig, rec, st.pack_id)
    block = fy_engine.node_block(route, dimension, pack, rec)

    # 轻量记录：只累积已问维度，不伪造 confirmed_facts。
    if dimension:
        rec["asked_dims"].append({"dimension": dimension.get("id", ""), "turn": turn})
    rec["meta"]["last_node"] = node
    rec["meta"]["last_pack_id"] = st.pack_id
    rec["meta"]["last_pack_step"] = st.pack_step
    st.fy_record = rec
    st.fy_node = node
    st.fy_prev_node = prev
    st.fy_node_turns = turns
    st.fy_signals = sig
    st.fy_route = route
    return {
        "fy_node": node, "fy_prev_node": prev,
        "node_label": fy_engine.node_label(node),
        "hit_rule": str(route.get("hit_rule") or ""),
        "node_reason": route["reason"], "next_hint": route["next_hint"],
        "block": block, "safety_paused": False,
    }


def _cbt(st, fused: dict, risk_num: int, turn: int, intensity: float,
         incongruent: bool, intensity_source: str) -> dict:
    from protocol import active_protocol, decide_next, stage_block

    p = active_protocol()
    stage = st.cbt_stage or p["entry"]
    if stage not in p["stages"]:
        stage = p["entry"]
    signals = {
        "emotion": {"primary_emotion": fused.get("label", ""),
                    "intensity": intensity,
                    "valence": float(fused.get("valence") or 0),
                    "arousal": float(fused.get("arousal") or 0)},
        "risk_level": risk_num, "turn": turn,
        "stage_turns": st.stage_turns,
        "modality_inconsistent": bool(incongruent),
    }
    nxt, why = decide_next(p, stage, signals, st.stage_turns)
    tracer.cbt_stage(st.session_id, stage, nxt, turn=turn)
    tracer.log(
        "protocol.decision", f"方案 {p['id']}：{stage} → {nxt}（{why}）",
        session_id=st.session_id, turn=turn, school="cbt", bridge="companion",
        protocol=p["id"], **{"from": stage, "to": nxt}, reason=why,
        intensity_source=intensity_source)
    st.cbt_stage = nxt
    st.stage_turns = st.stage_turns + 1 if nxt == stage else 0
    return {
        "cbt_stage": nxt, "prev_node": stage,
        "node_reason": why, "hit_rule": "protocol.decide_next",
        "block": "\n" + stage_block(p, stage),
        "protocol_id": p["id"], "safety_paused": False,
    }


def run(st, text: str, fused: dict, risk_this_turn: str,
        risk_cumulative: str, turn: int, intensity: float,
        intensity_source: str, incongruent: bool = False) -> dict:
    """一轮旁路判定。返回可直接拼进陪伴 meta 的字典。"""
    s = get_settings()
    school = st.school
    base = {
        "school": school, "bridge_enabled": bool(s.companion_fy),
        "fy_node": "", "fy_prev_node": "", "node_label": "",
        "cbt_stage": "", "next_hint": "", "node_reason": "",
        "hit_rule": "", "block": "", "safety_paused": False,
        "intensity_source": intensity_source,
    }
    if not s.companion_fy:
        return base
    # 与主链 keep_max 一致：累计等级与本轮等级取最大值。
    num = max(_RISK_NUM.get(risk_this_turn, 0),
              _RISK_NUM.get(risk_cumulative, 0))
    if school == "fy":
        out = _fy(st, text, fused, num, turn, intensity, intensity_source)
    else:
        out = _cbt(st, fused, num, turn, intensity, incongruent,
                   intensity_source)
    return {**base, **out}
