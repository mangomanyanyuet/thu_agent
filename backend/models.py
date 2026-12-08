"""数据模型。

- Pydantic 模型用于 LLM 结构化输出与 API 交互（强校验，杜绝解析失败）
- dataclass 用于 DB 行映射
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, field_validator

# ---------------------------------------------------------------- 枚举
RISK_ORDER = {"none": 0, "low": 1, "moderate": 2, "high": 3, "imminent": 4}
RISK_LABEL_CN = {
    "none": "无风险",
    "low": "轻度",
    "moderate": "中度",
    "high": "重度",
    "imminent": "危急",
}


class RiskLevel(str, Enum):
    none = "none"
    low = "low"
    moderate = "moderate"
    high = "high"
    imminent = "imminent"


class EmotionLabel(str, Enum):
    """统一情绪标签集 —— 中文 8 类（PRD §6.3.4）。

    历史上长期对话用英文（joy / sadness / shame / ...），陪伴会话用中文
    （愉悦 / 低落 / ...）。两份数据都往 daily_record 和报告里落，
    同一份情绪出现两套口径，无法跨路径比较，也无法统一画图。

    这里统一为中文 8 类。成员名保留英文（代码里照旧用），**值**改为中文。
    旧英文名 neutral / shame / numbness 作为别名指向最接近的中文标签：
    Python Enum 中值相同的成员自动成为别名，`EmotionLabel("低落")` 会
    返回 sadness，`EmotionLabel.shame is EmotionLabel.sadness` 为真。
    这样历史数据与 LLM 偶发输出英文时不会直接校验失败。
    """

    joy = "愉悦"
    calm = "平静"
    anxiety = "焦虑"
    sadness = "低落"
    anger = "烦躁"
    fatigue = "疲惫"
    fear = "紧张"
    surprise = "惊讶"

    # ---- 兼容别名（值相同即别名）----
    neutral = "平静"
    shame = "低落"
    numbness = "低落"


# 英文/同义写法 -> 规范中文标签。用于 LLM 输出不合规时的兜底映射。
EMOTION_ALIASES: dict[str, str] = {
    "joy": "愉悦", "happy": "愉悦", "愉悦": "愉悦", "高兴": "愉悦",
    "calm": "平静", "neutral": "平静", "平静": "平静", "平和": "平静",
    "anxiety": "焦虑", "anxious": "焦虑", "焦虑": "焦虑",
    "sadness": "低落", "sad": "低落", "低落": "低落", "抑郁": "低落",
    "shame": "低落", "numbness": "低落", "麻木": "低落",
    "anger": "烦躁", "angry": "烦躁", "烦躁": "烦躁", "愤怒": "烦躁",
    "fatigue": "疲惫", "tired": "疲惫", "疲惫": "疲惫", "累": "疲惫",
    "fear": "紧张", "紧张": "紧张", "恐惧": "紧张",
    "surprise": "惊讶", "惊讶": "惊讶",
}


def coerce_emotion_label(v: object) -> str:
    """把任意写法（英文/中文/大小写）规整成 8 类中文标签之一。"""
    key = str(v or "").strip().lower()
    if key in EMOTION_ALIASES:
        return EMOTION_ALIASES[key]
    # 子串匹配兜底
    for k, zh in EMOTION_ALIASES.items():
        if k in key:
            return zh
    return "平静"


# ------------------------------------------------- LLM 结构化输出容错
# 模型常把「单个字符串」写成数组、把「整数」写成小数、把「布尔」写成
# 0~1 置信度。这些是格式差异，不是判定失败；若直接让 Pydantic 抛错，
# llm.structured() 会静默回落 MockLLM，连正确的风险等级一起丢掉。
def _coerce_text(v: object) -> str:
    """数组 → 用分号拼成一句原文；None → 空串；其余 → 字符串。"""
    if isinstance(v, (list, tuple)):
        return "；".join(str(x).strip() for x in v if x)
    return "" if v is None else str(v)


def _coerce_int(v: object, lo: int = 0, hi: int = 10) -> int:
    """小数/字符串强度值取整并夹到合法区间；无法转换时给下界。"""
    try:
        return max(lo, min(hi, round(float(v))))
    except (TypeError, ValueError):
        return lo


def _coerce_bool(v: object) -> bool:
    """数值按 0.5 阈值归一；字符串按常见真值写法归一。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return float(v) >= 0.5
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes", "是", "有")
    return False


class CBTStage(str, Enum):
    none = "none"
    affect_labeling = "affect_labeling"
    situation = "situation"
    automatic_thought = "automatic_thought"
    distortion = "distortion"
    socratic = "socratic"
    alternative = "alternative"
    behavior = "behavior"
    wrapup = "wrapup"


# ---------------------------------------------------------------- LLM 结构化输出
class EmotionAssessment(BaseModel):
    """情绪评估节点的结构化输出。"""

    primary_emotion: EmotionLabel
    intensity: int = Field(ge=0, le=10, description="情绪强度 0-10")
    valence: float = Field(ge=-1, le=1, description="效价 -1 极度负面 ~ 1 极度正面")
    # 量纲与陪伴会话的 EMOTION_PROTOTYPE 对齐：[-1, 1]，-1 平静/低迷，1 激动
    # 早期这里是 [0,1]，两条路径的 arousal 无法直接比较
    arousal: float = Field(ge=-1, le=1, description="唤醒度 -1 平静/低迷 ~ 1 激动")
    emotion_confidence: float = Field(
        ge=0, le=1, default=0.6, description="情绪判断的把握 0-1"
    )
    themes: list[str] = Field(default_factory=list, description="提及的主题，如 工作/亲密关系/睡眠")
    cognitive_distortions: list[str] = Field(
        default_factory=list, description="认知歪曲：灾难化/全或无/读心/过度概括/情绪化推理 等"
    )
    rationale: str = Field(default="", description="简要判断依据")

    @field_validator("primary_emotion", mode="before")
    @classmethod
    def _coerce_label(cls, v: object) -> object:
        """LLM 偶尔输出英文或不合规写法，直接校验失败会整轮回落 mock。"""
        try:
            return EmotionLabel(v)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            return coerce_emotion_label(v)

    @field_validator("intensity", mode="before")
    @classmethod
    def _coerce_intensity(cls, v: object) -> int:
        return _coerce_int(v)


class RiskAssessment(BaseModel):
    """风险检测通道的结构化输出（独立于对话生成）。"""

    level: RiskLevel
    has_ideation: bool = False
    has_plan: bool = False
    has_preparation: bool = False
    has_intent: bool = False
    protective_factors: list[str] = Field(default_factory=list)
    evidence: str = Field(default="", description="触发判定的原话片段，留证据")
    confidence: float = Field(ge=0, le=1, default=0.5)

    @field_validator("evidence", mode="before")
    @classmethod
    def _coerce_evidence(cls, v: object) -> str:
        return _coerce_text(v)


class TurnAssessment(BaseModel):
    """一次调用同时产出「情绪评估」与「风险判定」。

    为什么合并：两者读的是同一份上下文，分开调用会让每次对话多一轮完整推理。
    在 hy3 这类推理模型上，推理 token 占总量的 90%+，合并后每轮可省约 12s。

    注意：这里合的是「两个评估任务」，**不是**把风险判定并入对话生成 ——
    风险检测与对话生成仍然分属不同节点（见 graph.py），解耦原则不变。
    """

    # --- 情绪 ---
    primary_emotion: EmotionLabel
    intensity: int = Field(ge=0, le=10, description="情绪强度 0-10")
    valence: float = Field(ge=-1, le=1, description="效价 -1 极度负面 ~ 1 极度正面")
    # 与陪伴会话对齐：[-1,1]
    arousal: float = Field(ge=-1, le=1, default=0.0, description="唤醒度 -1 平静/低迷 ~ 1 激动")
    emotion_confidence: float = Field(
        ge=0, le=1, default=0.6, description="情绪判断的把握 0-1"
    )
    themes: list[str] = Field(default_factory=list, description="提及的主题，如 工作/亲密关系/睡眠")
    cognitive_distortions: list[str] = Field(
        default_factory=list, description="认知歪曲：灾难化/全或无/读心/过度概括/情绪化推理 等"
    )
    emotion_rationale: str = Field(default="", description="情绪判断依据")

    @field_validator("primary_emotion", mode="before")
    @classmethod
    def _coerce_label(cls, v: object) -> object:
        try:
            return EmotionLabel(v)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            return coerce_emotion_label(v)

    @field_validator("intensity", mode="before")
    @classmethod
    def _coerce_intensity(cls, v: object) -> int:
        """LLM 常把强度写成 6.5；取整并夹到 0-10，避免整轮回落 mock。"""
        return _coerce_int(v)

    @field_validator("risk_evidence", mode="before")
    @classmethod
    def _coerce_evidence(cls, v: object) -> str:
        """LLM 常把证据写成数组；拼成一句原文，绝不因格式丢掉风险等级。"""
        return _coerce_text(v)

    # --- 风险（保守判定，宁可高估不可低估）---
    risk_level: RiskLevel = Field(default=RiskLevel.none, description="自杀/自伤风险等级")
    has_ideation: bool = Field(default=False, description="是否有自杀意念")
    has_plan: bool = Field(default=False, description="是否有具体计划")
    has_preparation: bool = Field(default=False, description="是否有准备行为")
    has_intent: bool = Field(default=False, description="是否有实施意图")
    protective_factors: list[str] = Field(default_factory=list, description="保护性因素")
    risk_evidence: str = Field(default="", description="触发判定的原话片段，务必原文引用")
    risk_confidence: float = Field(ge=0, le=1, default=0.5, description="判定置信度")
    risk_rationale: str = Field(default="", description="风险判断依据")

    def to_emotion(self) -> dict:
        # primary_emotion 已是中文 8 类（见 EmotionLabel），两条路径口径一致
        return {
            "primary_emotion": self.primary_emotion.value,
            "intensity": self.intensity,
            "valence": self.valence,
            "arousal": self.arousal,
            "confidence": self.emotion_confidence,
            "themes": self.themes,
            "cognitive_distortions": self.cognitive_distortions,
            "rationale": self.emotion_rationale,
        }

    def to_risk(self) -> dict:
        return {
            "level": ["none", "low", "moderate", "high", "imminent"].index(self.risk_level.value),
            "evidence": self.risk_evidence,
            "source": "model",
            "has_plan": self.has_plan,
            "has_preparation": self.has_preparation,
            "has_intent": self.has_intent,
            "confidence": self.risk_confidence,
        }


class ExtractedFacts(BaseModel):
    """记忆写回节点：从本轮对话抽取的长期事实。"""

    profile_facts: list[str] = Field(
        default_factory=list, description="稳定的用户事实，如 '有一只叫豆豆的猫'"
    )
    triggers: list[str] = Field(default_factory=list, description="触发源，如 '被领导当众批评'")
    events: list[str] = Field(default_factory=list, description="近期事件")
    preferences: list[str] = Field(default_factory=list, description="沟通偏好")
    personality_traits: list[str] = Field(
        default_factory=list,
        description="人格特质：仅用户明确自述的稳定特质或归因习惯，如 '对自己要求很高'",
    )
    coping_style: list[str] = Field(
        default_factory=list,
        description="应对方式：仅用户明确说过的做法，如 '会去跑步'/'找朋友聊'",
    )


class AudioFeatures(BaseModel):
    """语音感知层输出的声学特征（结构化，只把摘要送进上下文）。"""

    duration_sec: float = 0.0
    speech_ratio: float | None = Field(None, description="语音段占总时长比例")
    pause_ratio: float | None = Field(None, description="静音/停顿占比")
    syllable_rate: float | None = Field(None, description="近似音节速率（音节/秒）")
    f0_mean_hz: float | None = Field(None, description="基频均值")
    f0_std: float | None = Field(None, description="基频标准差，越小语调越平")
    energy_db: float | None = Field(None, description="平均能量（dBFS）")
    segments: int = Field(0, description="检出的语音段数")


class DailySummary(BaseModel):
    """感知层输出：每日多模态记录的结构化摘要。"""

    transcript: str = ""
    narrative: str = ""
    video_features: dict[str, Any] = Field(default_factory=dict)
    audio_features: dict[str, Any] = Field(default_factory=dict)
    narrative_analysis: dict[str, Any] = Field(default_factory=dict)
    modality_summary: str = ""
    inconsistency: bool = False


# ---------------------------------------------------------------- DB 行
@dataclass
class UserProfile:
    user_id: str
    nickname: str = ""
    personality_traits: list[str] = field(default_factory=list)
    coping_style: list[str] = field(default_factory=list)
    social_support: list[str] = field(default_factory=list)
    known_triggers: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    preferences: list[str] = field(default_factory=list)
    baseline_emotion: dict[str, float] = field(default_factory=dict)
    updated_at: str = ""


@dataclass
class DailyRecord:
    id: int | None
    user_id: str
    date: str
    video_uri: str = ""
    transcript: str = ""
    narrative: str = ""
    video_features: dict[str, Any] = field(default_factory=dict)
    audio_features: dict[str, Any] = field(default_factory=dict)
    narrative_analysis: dict[str, Any] = field(default_factory=dict)
    modality_summary: str = ""
    inconsistency: bool = False
    created_at: str = ""


@dataclass
class ScaleScore:
    id: int | None
    user_id: str
    date: str
    scale_name: str
    item_scores: list[int]
    total_score: int
    delta_vs_last: int
    delta_vs_baseline: int
    severity: str
    created_at: str = ""


@dataclass
class RiskFlag:
    id: int | None
    user_id: str
    session_id: str
    ts: str
    source: str  # rule | model | scale_item | multimodal
    evidence: str
    level: str
    cssrs_dimension: str = ""
    handled: bool = False
    handled_by: str = ""
    handled_note: str = ""


@dataclass
class SessionRow:
    id: str
    user_id: str
    started_at: str
    ended_at: str = ""
    summary: str = ""
    last_risk: str = "none"
    cbt_stage: str = "none"
    interrupted: bool = False
    # 常规会谈流派：cbt（原有）或 fy（独立节点引擎）。旧数据回填 cbt。
    school: str = "cbt"


@dataclass
class MessageRow:
    id: int | None
    session_id: str
    role: str  # user | assistant | system
    content: str
    emotion: str = ""
    risk_level: str = "none"
    meta: dict[str, Any] = field(default_factory=dict)
    ts: str = ""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class FyRecordRow:
    """流派 B 的跨轮咨询流程记录；与长期画像分开保存。"""
    session_id: str
    record: dict[str, Any] = field(default_factory=dict)
    version: str = ""
    updated_at: str = ""


# ---------------------------------------------------------------- 流派 B：fy
_FY_INTENT_ALIASES = {
    "倾诉": "vent", "只想倾诉": "vent", "倣诉": "vent",
    "理解问题": "understand", "理解": "understand",
    "缓解当下": "relief", "缓解": "relief",
    "寻求办法": "solve", "想办法": "solve",
    "不明确": "unclear", "未知": "unclear",
    "vent": "vent", "understand": "understand", "relief": "relief",
    "solve": "solve", "unclear": "unclear",
}
_FY_DOMAIN_ALIASES = {
    "school_avoidance": "school_avoidance", "返校/学校回避": "school_avoidance",
    "返校": "school_avoidance", "学校回避": "school_avoidance",
    "low_mood": "low_mood", "情绪低落/动力不足": "low_mood",
    "情绪低落": "low_mood", "动力不足": "low_mood",
    "anxiety": "anxiety", "担忧与焦虑": "anxiety", "担忧": "anxiety", "焦虑": "anxiety",
    "family_conflict": "family_conflict", "家庭冲突": "family_conflict",
    "attention_executive": "attention_executive", "注意力与执行困难": "attention_executive",
    "peer_relationship": "peer_relationship", "同伴关系": "peer_relationship",
}
_FY_HYPOTHESIS_ALIASES = {
    "认可": "confirmed", "已认可": "confirmed", "confirmed": "confirmed",
    "纠正": "corrected", "已纠正": "corrected", "corrected": "corrected",
    "不认可": "rejected", "已否定": "rejected", "rejected": "rejected",
    "未回答": "none", "none": "none", "未知": "none",
}
_FY_ACTION_ALIASES = {
    "共情": "empathy", "倾听": "empathy", "empathy": "empathy",
    "澄清": "clarify", "clarify": "clarify",
    "追问": "probe", "probe": "probe",
    "核实": "verify", "verify": "verify",
    "能力包": "pack", "稳定": "pack", "pack": "pack",
    "收束": "wrapup", "wrapup": "wrapup",
}


def _fy_enum(value: Any, aliases: dict[str, str], default: str) -> str:
    v = str(value or "").strip()
    return aliases.get(v, v if v in aliases.values() else default)


class FyDomainHit(BaseModel):
    id: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)
    needs_verify: bool = True


class FyAssessment(BaseModel):
    """fy_assess 的本轮信号；每轮刷新，不隐式沿用上一轮。"""
    user_intent: str = "unclear"
    consent: bool | None = None
    refused: bool = False
    wants_end: bool = False
    info_sufficient: bool = False
    gap_value: float = Field(default=0.8, ge=0, le=1)
    burden: float = Field(default=0.0, ge=0, le=1)
    domain_ids: list[FyDomainHit] = Field(default_factory=list)
    hypothesis_response: str = "none"
    topic_changed: bool = False
    method_effective: bool | None = None
    goal_clear: bool = False
    repeated_worry: bool = False
    communication_difficulty: bool = False
    rationale: str = ""

    @field_validator("user_intent", mode="before")
    @classmethod
    def _intent(cls, v):
        return _fy_enum(v, _FY_INTENT_ALIASES, "unclear")

    @field_validator("hypothesis_response", mode="before")
    @classmethod
    def _hypothesis(cls, v):
        return _fy_enum(v, _FY_HYPOTHESIS_ALIASES, "none")

    @field_validator("domain_ids", mode="before")
    @classmethod
    def _domains(cls, v):
        if not isinstance(v, list):
            return []
        out = []
        for item in v:
            if isinstance(item, str):
                raw = {"id": item}
            elif isinstance(item, dict):
                raw = dict(item)
            elif isinstance(item, FyDomainHit):
                raw = item.model_dump()
            else:
                continue
            did = str(raw.get("id") or raw.get("domain_id") or "").strip()
            if not did:
                continue
            try:
                conf = float(raw.get("confidence", 0.5))
            except (TypeError, ValueError):
                conf = 0.5
            out.append({
                "id": _FY_DOMAIN_ALIASES.get(did, did),
                "confidence": max(0.0, min(1.0, conf)),
                "needs_verify": bool(raw.get("needs_verify", True)),
            })
        return out

    @field_validator("refused", "wants_end", "info_sufficient", "topic_changed",
                     "goal_clear", "repeated_worry", "communication_difficulty",
                     mode="before")
    @classmethod
    def _coerce_flag(cls, v: object) -> bool:
        """LLM 有时把布尔信号给成 0~1 置信度；归一后不丢整条信号。"""
        return _coerce_bool(v)


class FyOutput(BaseModel):
    """fy_respond 的同一次结构化输出；reply_text 是唯一展示给用户的文本。"""
    current_node: str = "N1"
    next_node: str = "N1"
    reason_code: str = ""
    user_intent: str = "unclear"
    domain_ids: list[Any] = Field(default_factory=list)
    known: list[Any] = Field(default_factory=list)
    unknown: list[Any] = Field(default_factory=list)
    selected_action: str = "empathy"
    reply_text: str = ""
    memory_patch: dict[str, Any] = Field(default_factory=dict)
    safety_route: str = "normal"
    selected_dimension: str = ""
    question: str = ""
    pack_id: str = ""
    pack_step: int = 0

    @field_validator("user_intent", mode="before")
    @classmethod
    def _intent(cls, v):
        return _fy_enum(v, _FY_INTENT_ALIASES, "unclear")

    @field_validator("selected_action", mode="before")
    @classmethod
    def _action(cls, v):
        return _fy_enum(v, _FY_ACTION_ALIASES, "empathy")

    @field_validator("domain_ids", mode="before")
    @classmethod
    def _domains(cls, v):
        if not isinstance(v, list):
            return []
        out = []
        for item in v:
            did = item.get("id") if isinstance(item, dict) else item
            if did:
                out.append(_FY_DOMAIN_ALIASES.get(str(did), str(did)))
        return out

    @field_validator("reply_text", mode="before")
    @classmethod
    def _reply(cls, v):
        return "" if v is None else str(v)
