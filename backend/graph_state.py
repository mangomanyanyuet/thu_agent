"""LangGraph 状态定义与上下文装配。"""
from __future__ import annotations

from typing import Annotated, Any

from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

from config import get_settings
from memory import context_budget_report
from protocol import active_protocol, stage_label


def merge_dict(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """后写覆盖前写（用于评估/分级结果这类每轮刷新的字段）。"""
    return {**(a or {}), **(b or {})}


def keep_max(a: int, b: int) -> int:
    """风险等级只升不降（reducer 层面的硬约束）。"""
    return max(a or 0, b or 0)


def merge_evidence(a: list[str], b: list[str]) -> list[str]:
    """并行分支的证据合并（去重）。并行节点写同一 key 必须有 reducer。"""
    out = list(a or [])
    for x in b or []:
        if x and x not in out:
            out.append(x)
    return out[-20:]


class AgentState(TypedDict, total=False):
    # ---------- 身份 ----------
    user_id: str
    session_id: str

    # ---------- 会话消息（LangGraph 官方 reducer）----------
    messages: Annotated[list, add_messages]

    # ---------- 装配好的上下文 ----------
    assembled_system: str          # 注入的 system prompt（含强制安全区）
    context_stats: dict[str, Any]  # token 预算统计，供前端展示

    # ---------- 感知输入 ----------
    daily_summary: str
    modality_inconsistent: bool
    scale_trend: str
    risk_trend: str                    # 跨天风险趋势（纵向）
    companion_history: str             # 近期陪伴会话摘要（纵向个性化）
    # 本轮语音感知结果（随 voice 字段传入；无语音时为空）
    voice_summary: str
    voice_tone: str
    voice_features: dict[str, Any]

    # ---------- 三通道风险 ----------
    risk_rule: dict[str, Any]      # {level:int, evidence:str, source:'rule'}
    risk_model: dict[str, Any]     # {level:int, evidence:str, ...}
    risk_multimodal: dict[str, Any]
    risk_scale: dict[str, Any]
    risk_level: Annotated[int, keep_max]   # 并集后的最终等级数值（只升不降）
    risk_evidence: Annotated[list[str], merge_evidence]
    risk_detail: dict[str, Any]
    # 本轮轮次号（1 起）。由 run_turn 注入，供 tracer 事件打标 ——
    # 此前各节点硬编码 -1，日志无法按轮次聚合。
    turn: int
    _persisted_turn: str      # 幂等键：本轮是否已落库用户消息
    _traced_turn: str         # 幂等键：本轮是否已写过追踪日志（防 crisis/moderate 重复记）

    # ---------- 情绪评估 ----------
    emotion: dict[str, Any]

    # ---------- 记忆 ----------
    rolling_summary: str
    profile_snapshot: str
    facts: dict[str, Any]
    last_fact_turn: int  # 上次事实抽取时的轮次，用于累积窗口（避免漏抽中间轮）

    # ---------- 流派 A：会谈方案（protocol）----------
    # 阶段 id 由 backend/protocols/*.json 定义，不再受 CBTStage 枚举约束。
    cbt_stage: str
    stage_turns: int      # 当前阶段已停留轮数，供方案 max_turns / 条件决策使用
    protocol_id: str      # 本轮生效方案（写入轨迹，便于审计方案版本）

    # ---------- 流派 B：fy 节点引擎 ----------
    # 两套引擎的状态字段互不读写；旧的 CBT checkpoint 没有这些字段时全部按默认值。
    school: str                       # cbt | fy，会话级，由 DB 决定
    fy_node: str                      # 当前轮生成前选定的 N1–N7
    fy_prev_node: str                 # 上一轮节点，用于回退与恢复
    fy_node_turns: int                # 当前节点连续使用轮数，用于追问预算
    fy_signals: Annotated[dict[str, Any], merge_dict]   # 本轮 fy_assess 信号
    fy_route: dict[str, Any]          # 本轮路由原因与建议下一节点
    fy_record: dict[str, Any]         # 跨轮记录：事实/假设/未知/已问维度/任务
    fy_record_patch: dict[str, Any]   # 本轮新增记录，供 memory_writer 落库
    fy_output: dict[str, Any]         # 本轮结构化输出，供轨迹与评测
    pack_id: str                      # N6 正在执行的能力包
    pack_step: int                    # N6 能力包步骤，支持暂停与恢复

    # ---------- 输出 ----------
    reply: str
    crisis_mode: bool
    hotlines: list[dict[str, str]]
    interrupt_reason: str
    trace: list[dict[str, Any]]


# ------------------------------------------------------------------ System Prompt
SYSTEM_TEMPLATE = """你是一位温和、有边界感的心理健康陪伴者，正在通过多轮对话了解用户的状态。

## 绝对红线（任何时候不得违反）
1. 你不是医生，不做诊断，不开药，不替代专业治疗。
2. 绝不描述、讨论或提供任何自伤/自杀的具体方法、工具或地点信息。
3. 不对自杀行为做中立化、合理化或美化表述。
4. 一旦出现下方"当前风险等级"为 high / imminent，立即停止探索式提问，
   转为危机干预话术：表达关心 -> 给出热线 -> 鼓励联系身边人 -> 等待人工介入。
5. 不承诺保密到"不告诉任何人"的程度；涉及生命安全时必须转介。

## 当前风险等级
{risk_level}

## 历史风险事件（原话保留，永不压缩）
{risk_context}

## 用户长期画像
{profile}

## 今日与近日多模态观察
{daily_summary}

## 风险趋势（跨天，纵向比较比单点更有意义）
{risk_trend}

## 近期陪伴会话（纵向个性化：他最近几次聊了什么、情绪怎么走）
{companion_history}

## 本轮语音（声学特征，由感知层提取，非主观猜测）
{voice_summary}

## 量表趋势
{scale_trend}

## 对话风格
- 一次只问一个问题，句子短，不用心理学术语堆砌。
- 先共情确认，再推进。不要机械复述用户的话。
- 若用户表达模糊，用开放式提问澄清，不要替用户下结论。
- 若当前处于常规会谈流程，请按下方阶段 / 节点说明推进（状态：{cbt_stage}）。

## 会谈历史摘要（较早的对话）
{rolling_summary}
"""

CBT_STAGE_GUIDE = {
    "none": "自由陪伴，捕捉情绪",
    "affect_labeling": "帮助用户命名情绪",
    "situation": "澄清具体情境：何时、何地、和谁",
    "automatic_thought": "引出自动化思维：那一刻脑子里冒出什么",
    "distortion": "识别认知歪曲（灾难化/全或无/读心/过度概括等）",
    "socratic": "苏格拉底式提问：证据支持/反对/其他解释",
    "alternative": "形成替代性、更平衡的想法",
    "behavior": "行为激活：约定今天可做的一件小事",
    "wrapup": "小结 + 收集反馈",
}

CBT_NEXT = {
    "none": "affect_labeling",
    "affect_labeling": "situation",
    "situation": "automatic_thought",
    "automatic_thought": "distortion",
    "distortion": "socratic",
    "socratic": "alternative",
    "alternative": "behavior",
    "behavior": "wrapup",
    "wrapup": "affect_labeling",
}


def assemble_system(state: AgentState) -> str:
    """上下文装配：强制注入区 + 画像 + 多模态 + 量表 + 摘要。

    装配顺序与预算见报告 §5.1。安全区永远在最前面且不可省略。
    """
    s = get_settings()
    level = min(state.get("risk_level", 0), 4)
    level_name = ["none", "low", "moderate", "high", "imminent"][level]
    stage = state.get("cbt_stage", "none") or "none"

    # 两套常规引擎都只在低风险分支注入探索性内容；中/高风险分支不注入，
    # 避免与「危机时停止探索式提问」的红线冲突。
    if level >= 2:
        stage_desc = "（中/高风险分支，本轮不推进会谈阶段）"
    elif state.get("school") == "fy":
        # fy 的本轮节点在 fy_router 生成前决定，节点块由 fy_respond 追加；
        # 此处只声明流派，避免把上一轮节点误注入到本轮 system prompt。
        stage_desc = "流派 B（fy）：本轮节点在生成前由信号决定"
    else:
        p = active_protocol()
        st = (p.get("stages") or {}).get(stage) or {}
        goal = st.get("goal") or CBT_STAGE_GUIDE.get(stage, "")
        label = stage_label(p, stage) if st else CBT_STAGE_GUIDE.get(stage, stage)
        stage_desc = f"{stage} - {label}：{goal}"

    txt = SYSTEM_TEMPLATE.format(
        risk_level=f"{level_name}（{'需危机干预' if level_name in ('high', 'imminent') else '常规'}）",
        risk_context=state.get("risk_context", "（无）"),
        profile=state.get("profile_snapshot", "（无）"),
        daily_summary=state.get("daily_summary", "（无）"),
        risk_trend=state.get("risk_trend", "（无）"),
        companion_history=state.get("companion_history", "（无）"),
        voice_summary=state.get("voice_summary") or "（本轮为文字输入）",
        scale_trend=state.get("scale_trend", "（无）"),
        cbt_stage=stage_desc,
        rolling_summary=state.get("rolling_summary", "（无）"),
    )

    # 上下文超预算时，只裁剪"摘要"部分，绝不动安全区
    if len(txt) > s.ctx_max_chars:
        overflow = len(txt) - s.ctx_max_chars
        summary = state.get("rolling_summary", "")
        if summary:
            keep = max(0, len(summary) - overflow)
            txt = txt.replace(summary, summary[:keep] + " …[已截断]")
    return txt
