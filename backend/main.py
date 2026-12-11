"""FastAPI 服务入口。"""
from __future__ import annotations

import csv
import io
import json
import os
import sys
import threading
from pathlib import Path
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import JSONResponse, Response, StreamingResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from config import get_settings  # noqa: E402
from mini import router as mini_router  # noqa: E402
from schemas import (  # noqa: E402
    ChatRequest,
    CompanionConsent,
    CompanionQuality,
    CompanionStart,
    CompanionTurn,
    DailyReportRequest,
    ProfileUpdate,
    ReviewRequest,
    ScaleSubmitRequest,
    SchoolSwitchRequest,
    SimRunRequest,
    SimTurnRequest,
    RiskRulesPreviewRequest,
    RiskRulesUploadTextRequest,
    RiskRulesVisualRequest,
    RiskRulesDiffRequest,
    RiskRulesRegressionRequest,
    DiaryGenerateRequest,
)

settings = get_settings()

app = FastAPI(title=settings.app_name, version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_origins.split(",")],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 小程序适配层：同步接口 + 会话自愈 + 聚合配置（详见 mini.py 文档字符串）
app.include_router(mini_router)


# ------------------------------------------------------------------ 鉴权
# 白名单：这些路径不需要登录
AUTH_WHITELIST = (
    "/api/auth/",
    "/api/health",
    "/api/asr/status",
    "/docs", "/redoc", "/openapi.json",
)


def _current_session(request) -> dict | None:
    token = request.headers.get("x-auth-token") or request.query_params.get("token")
    if not token:
        return None
    import auth as auth_mod

    return auth_mod.verify_token(token)


def _json_body_user_id(raw: bytes) -> str | None:
    """从 JSON 请求体里取 user_id（POST 接口普遍把身份放在 body 里）。"""
    if not raw:
        return None
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(obj, dict):
        v = obj.get("user_id")
        return str(v) if v else None
    return None


@app.middleware("http")
async def auth_middleware(request, call_next):
    """统一鉴权 + 越权拦截。

    两件事：
    1. 除白名单外，/api/* 必须带有效 token（401）。
    2. 请求里指定的 user_id 必须与登录身份一致（403）。

    第 2 条是必须的：只校验 token 不校验身份，登录 A 账号就能读 B 的数据
    （实测过：`/api/overview/u_demo` 用 alice 的 token 能拿到 demo 的全部
    概览 —— 这就是典型的越权/IDOR）。

    放在中间件而不是每个路由加依赖，是为了避免"新加接口忘记鉴权"。
    """
    from fastapi.responses import JSONResponse

    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)
    if any(path.startswith(p) for p in AUTH_WHITELIST):
        return await call_next(request)
    if not get_settings().require_auth:
        return await call_next(request)

    session = _current_session(request)
    if session is None:
        return JSONResponse(
            status_code=401,
            content={"detail": "未登录或登录已过期，请重新登录"},
        )
    request.state.user = session

    # ---- 越权检查：收集请求里出现的所有 user_id ----
    requested: list[str] = []
    q = request.query_params.get("user_id")
    if q:
        requested.append(q)
    # 路径里的 u_xxx（如 /api/overview/u_demo）
    requested += [s for s in path.split("/") if s.startswith("u_")]
    # 请求体里的 user_id
    raw = b""
    if request.method in ("POST", "PUT", "PATCH"):
        raw = await request.body()
        b = _json_body_user_id(raw)
        if b:
            requested.append(b)

    bad = [u for u in requested if u and u != session["user_id"]]
    if bad:
        return JSONResponse(
            status_code=403,
            content={"detail": f"无权访问用户 {bad[0]} 的数据"},
        )

    # body 被读过后必须重新灌回去，否则下游路由拿到空 body
    if raw:
        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        request = Request(request.scope, receive)

    return await call_next(request)


def require_user(request) -> dict:
    """取当前登录身份；未开启鉴权时回退为匿名（仅 demo 模式）。"""
    s = getattr(request.state, "user", None)
    if s:
        return s
    if get_settings().require_auth:
        raise HTTPException(401, "未登录")
    return {"user_id": "", "username": "anonymous"}


class RegisterRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str


@app.post(f"{settings.api_prefix}/auth/register")
def auth_register(req: RegisterRequest):
    import auth as auth_mod

    try:
        return auth_mod.register(req.username, req.password, req.display_name)
    except auth_mod.AuthError as e:
        raise HTTPException(400, str(e)) from e


@app.post(f"{settings.api_prefix}/auth/login")
def auth_login(req: LoginRequest):
    import auth as auth_mod

    try:
        return auth_mod.login(req.username, req.password)
    except auth_mod.AuthError as e:
        # 统一文案，不区分"用户不存在"与"密码错误"，避免账号枚举
        raise HTTPException(401, str(e)) from e


@app.post(f"{settings.api_prefix}/auth/logout")
def auth_logout(request: Request):
    import auth as auth_mod

    auth_mod.revoke_token(request.headers.get("x-auth-token", ""))
    return {"ok": True}


@app.get(f"{settings.api_prefix}/auth/me")
def auth_me(request: Request):
    """注意：本路径在鉴权白名单里，中间件不会注入 request.state.user，
    所以这里必须自己校验 token，不能直接读 state。"""
    import auth as auth_mod

    if not get_settings().require_auth:
        return {"user_id": "", "username": "anonymous"}
    token = request.headers.get("x-auth-token") or request.query_params.get("token")
    s = auth_mod.verify_token(token) if token else None
    if not s:
        raise HTTPException(401, "未登录或登录已过期")
    return s


@app.get(f"{settings.api_prefix}/auth/hint")
def auth_hint():
    """登录页用来提示演示账号。

    只在「自动创建的演示账号还没被用过」时显示密码 —— 一旦有人登录过或
    改过密码，就不再提示，避免把一个已知密码长期暴露在登录页上。
    """
    import auth as auth_mod

    s = get_settings()
    if not s.require_auth:
        return {"require_auth": False, "demo": None}
    demo = auth_mod.default_account_untouched()
    return {"require_auth": True, "demo": demo}


# ------------------------------------------------------------------ 对话
@app.post(f"{settings.api_prefix}/chat")
def chat(req: ChatRequest):
    import graph
    import storage

    sid = req.session_id or graph.new_session(req.user_id, school=req.school)
    if not storage.get_session(sid):
        raise HTTPException(404, "session 不存在")

    result = graph.run_turn(req.user_id, sid, req.text,
                            voice=req.voice.model_dump() if req.voice else None)
    return {"session_id": sid, **result}


@app.post(f"{settings.api_prefix}/chat/stream")
def chat_stream(req: ChatRequest):
    """SSE 流式：先推元数据（风险/情绪），再逐字推回复。

    注意：安全语义要求「先判定、后生成」，所以风险分级结果在首个事件就下发，
    前端可在风险高时立即展示热线卡片，不必等正文流完。
    """
    import graph
    import storage

    sid = req.session_id or graph.new_session(req.user_id, school=req.school)
    if not storage.get_session(sid):
        raise HTTPException(404, "session 不存在")

    result = graph.run_turn(req.user_id, sid, req.text,
                            voice=req.voice.model_dump() if req.voice else None)

    def gen():
        import json
        meta = {k: v for k, v in result.items() if k != "reply"}
        yield f"event: meta\ndata: {json.dumps(meta, ensure_ascii=False)}\n\n"
        for ch in result.get("reply", ""):
            yield f"event: delta\ndata: {json.dumps({'t': ch}, ensure_ascii=False)}\n\n"
        yield f"event: done\ndata: {json.dumps({'session_id': sid}, ensure_ascii=False)}\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ------------------------------------------------------------------ 会谈方案（protocol）
class ProtocolSwitchRequest(BaseModel):
    id: str


@app.get(f"{settings.api_prefix}/protocol")
def get_protocol():
    """只读：生效方案、阶段中文标签、可选方案列表与校验状态。"""
    import protocol

    p = protocol.active_protocol()
    return {
        **protocol.summary(p),
        "status": protocol.active_status(),
        "available": protocol.list_protocols(),
    }


@app.get(f"{settings.api_prefix}/protocol/{{pid}}")
def get_protocol_detail(pid: str):
    """只读：查看某个方案全文与校验结果，不改变生效方案。"""
    import protocol

    path = protocol.PROTOCOL_DIR / f"{pid}.json"
    if not pid or pid.startswith("_") or not path.exists():
        raise HTTPException(404, "方案不存在")
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(400, f"方案文件不可读：{exc}")
    ok, errors, warns = protocol.validate_protocol(cfg, expected_id=pid)
    return {"id": pid, "valid": ok, "errors": errors,
            "warnings": warns, "protocol": cfg}


@app.post(f"{settings.api_prefix}/protocol/switch")
def switch_protocol(req: ProtocolSwitchRequest, request: Request):
    """切换生效方案（医生权限）；校验不通过则拒绝切换。"""
    _require_doctor(request)
    import protocol

    try:
        return protocol.set_active(req.id)
    except Exception as exc:  # noqa: BLE001  方案文件异常一律转成 400
        raise HTTPException(400, f"切换失败：{exc}")


@app.get(f"{settings.api_prefix}/fy/status")
def get_fy_status():
    """只读：流派 B 的配置状态与当前全局执行参数，便于切换前后核对。"""
    import config
    from fy import engine as fy_engine

    return {
        "schools": list(config.SCHOOLS),
        "default_school": config.get_settings().default_school,
        "config": fy_engine.config_status(),
        "validation": fy_engine.validate_all(),
    }


# ------------------------------------------------------------------ 日记 / 心情（豆包式改版）
@app.post(f"{settings.api_prefix}/diary/generate")
def diary_generate(req: DiaryGenerateRequest):
    """一次对话结束后生成日记+心情卡片。

    transcript 为空时自动从 session 的消息里拼用户原话。
    模型不可用时用规则兜底，保证必有产出（红线：不诊断、不美化危机）。
    """
    import diary
    from storage import list_messages

    transcript = (req.transcript or "").strip()
    if not transcript:
        rows = list_messages(req.session_id, limit=200)
        transcript = "\n".join(m.content for m in rows
                               if getattr(m, "role", "") == "user" and m.content)
    entry = diary.generate_diary(
        req.user_id, req.session_id, transcript,
        emotion_label=req.emotion_label, risk_level=req.risk_level,
    )
    return {"diary": entry}


@app.get(f"{settings.api_prefix}/diary/{{user_id}}")
def diary_list(user_id: str, limit: int = 30):
    """心情时间线：按时间倒序列出用户的日记。"""
    import diary

    return {"diaries": diary.list_diaries(user_id, limit)}


# ================================================================== 病人模拟（测试用）
def _sim_enabled() -> None:
    """可选项的总开关。关掉后 /api/sim/* 一律 403。

    模拟数据会写进会话/消息/风险事件/画像，演示与生产环境不该开放。
    """
    if not get_settings().enable_patient_sim:
        raise HTTPException(403, "病人模拟未开启（ENABLE_PATIENT_SIM=0）")


@app.get(f"{settings.api_prefix}/sim/voice/status")
def sim_voice_status():
    """语音联路的可用性（前端据此决定 tts 档是否可选）。

    与 `/api/asr/status` 同理：把「没装」和「装了但用不了」分开说，
    否则开关亮着却永远跑不出声音。
    """
    _sim_enabled()
    import asr
    import tts

    info = tts.describe()
    return {**info, "asr_available": asr.asr_available(),
            "asr_model_ready": asr.model_ready()}


@app.get(f"{settings.api_prefix}/sim/profiles")
def sim_profiles():
    """可选的风格 / 严重程度清单，供前端下拉框使用。"""
    _sim_enabled()
    from patient_agent import list_profiles
    return {"enabled": True, **list_profiles()}


@app.post(f"{settings.api_prefix}/sim/turn")
def sim_turn(req: SimTurnRequest):
    """跑**一轮**模拟对话：病人 Agent 出话 -> 陪伴 Agent 回复。

    与 /api/chat 完全隔离：不传 style/severity 的普通对话永远走真人输入。
    """
    _sim_enabled()
    import graph
    import simulate
    from patient_agent import STYLES, SEVERITIES

    if req.style not in STYLES:
        raise HTTPException(400, f"未知风格：{req.style}")
    if req.severity not in SEVERITIES:
        raise HTTPException(400, "严重程度须为 1~5")

    sid = req.session_id or graph.new_session(req.user_id)
    import storage
    if not storage.get_session(sid):
        raise HTTPException(404, "session 不存在")

    # 按会话复用：否则每点一次「跑一轮」披露曲线都从第 1 级重开
    from patient_voice import VoiceConfig

    patient = simulate.patient_of(
        sid, req.style, req.severity, req.seed, req.turns,
        voice=VoiceConfig(mode=req.voice, consistency=req.voice_consistency,
                          backend=req.tts_backend, strict=req.strict_asr))
    rec = simulate.run_one_turn(req.user_id, sid, patient,
                                doctor_reply=simulate.last_assistant_text(sid),
                                patient_text=req.patient_text,
                                auto_review=req.auto_review)
    return {"session_id": sid, "profile": patient.describe(), **rec}


@app.post(f"{settings.api_prefix}/sim/run")
def sim_run(req: SimRunRequest):
    """连续跑多轮，返回完整对练记录（含风险轨迹与首次挂起的轮次）。

    同步执行，轮数较多时会比较久；前端请限制 turns 并给出等待提示。
    """
    _sim_enabled()
    import simulate
    from patient_agent import STYLES, SEVERITIES

    if req.style not in STYLES:
        raise HTTPException(400, f"未知风格：{req.style}")
    if req.severity not in SEVERITIES:
        raise HTTPException(400, "严重程度须为 1~5")

    from patient_voice import VoiceConfig

    try:
        out = simulate.run_session(
            req.user_id, req.style, req.severity, req.turns,
            seed=req.seed, auto_review=req.auto_review,
            stop_on_crisis=req.stop_on_crisis, session_id=req.session_id,
            voice=VoiceConfig(mode=req.voice, consistency=req.voice_consistency,
                              backend=req.tts_backend, strict=req.strict_asr),
        )
    except KeyError:
        raise HTTPException(404, "session 不存在") from None
    return out


@app.get(f"{settings.api_prefix}/asr/status")
def asr_status():
    """ASR 可用性（前端据此决定麦克风按钮是否可用）。

    `available` 只代表包装了；`model_ready` 才代表权重已在本地、转写不会
    静默返回空文本。两者不一致时必须给出可操作的提示，否则按钮亮着却
    永远识别不出内容。
    """
    import asr
    ready = asr.model_ready()
    hint = ""
    if not asr.ASR_ENABLED:
        hint = "语音转写已关闭（ASR_ENABLED=0）；文字对话与声学特征不受影响"
    elif not asr.asr_available():
        hint = "未安装 faster-whisper：pip install faster-whisper"
    elif not ready:
        hint = (f"模型 {asr.ASR_MODEL_SIZE} 未就绪，首次转写需联网下载（约 "
                f"{asr.ASR_MODEL_SIZE_MB[asr.ASR_MODEL_SIZE]}MB）。若无法访问 "
                "huggingface.co，可设 HF_ENDPOINT=https://hf-mirror.com 与 "
                "HF_HUB_DISABLE_XET=1 后重启后端")
    return {"available": asr.asr_available(), "model_ready": ready,
            "enabled": asr.ASR_ENABLED, "model": asr.ASR_MODEL_SIZE, "hint": hint}


@app.post(f"{settings.api_prefix}/asr")
async def asr_transcribe(file: UploadFile = File(...), language: str = "zh"):
    """语音 -> 转写文本 + 声学特征 + 语气判定。

    注意：转写失败时 text 为空，但声学特征与语气仍会返回 ——
    语气是风险判定的多模态输入之一，不应因为 ASR 挂掉而丢失。
    """
    import asr

    data = await file.read()
    if not data:
        raise HTTPException(400, "音频为空")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(413, "音频过大（上限 25MB）")
    try:
        # 原来是 async 里直接同步调 asr.transcribe()，会卡住整个
        # uvicorn 事件循环：实测首次加载 147s 期间连 /api/asr/status
        # 都无响应。丢到线程池后其它接口照常服务。
        return await run_in_threadpool(asr.transcribe, data, language=language)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"语音处理失败：{exc}") from exc


@app.post(f"{settings.api_prefix}/sessions")
def create_session(user_id: str, cbt_stage: str = "none",
                   school: Literal["cbt", "fy"] | None = None):
    import graph
    return {"session_id": graph.new_session(user_id, cbt_stage, school)}


@app.post(f"{settings.api_prefix}/sessions/{{session_id}}/school")
def switch_session_school(session_id: str, req: SchoolSwitchRequest, user_id: str):
    """切换已有会话的流派；只改指针，不重置两套引擎各自的状态。"""
    import storage
    import tracer

    sess = storage.get_session(session_id)
    if not sess:
        raise HTTPException(404, "session 不存在")
    if sess.user_id != user_id:
        raise HTTPException(403, "无权切换该会话")
    old_school = getattr(sess, "school", "cbt") or "cbt"
    updated = storage.set_session_school(session_id, req.school)
    if not updated:
        raise HTTPException(404, "session 不存在")
    # 前端按最近一次切换事件截断阶段轨迹，避免同一会话反复切换时
    # 把上一流派的旧事件当成当前进度。
    tracer.log(
        "school.switch", f"会谈流派 {old_school} → {req.school}",
        session_id=session_id, user_id=user_id,
        **{"from": old_school, "to": req.school},
    )
    return {"session_id": session_id, "school": updated.school,
            "cbt_stage": updated.cbt_stage}


@app.get(f"{settings.api_prefix}/sessions/{{user_id}}")
def sessions_of(user_id: str):
    """会话列表 + 每日记录沉淀状态（顶栏会话选择器对齐可见性）。

    has_daily 由 daily_record.narrative_analysis.session_ids 反查，
    不受 /api/daily 的 limit 影响；pending_review 标出被风险审核挂起、
    因而还没走到 memory_writer 的会话（这类会话不会沉淀每日记录）。
    """
    from storage import daily_session_index, list_risk_flags, list_sessions
    idx = daily_session_index(user_id)
    pending = {
        f.session_id for f in list_risk_flags(
            user_id=user_id, unhandled_only=True, min_level=2, limit=500)
        if f.session_id and f.session_id != "daily"
    }
    out = []
    for s in list_sessions(user_id):
        d = s.__dict__
        d["has_daily"] = s.id in idx
        d["daily_dates"] = idx.get(s.id, [])
        d["pending_review"] = s.id in pending
        out.append(d)
    return out


@app.get(f"{settings.api_prefix}/messages/{{session_id}}")
def messages_of(session_id: str):
    from storage import list_messages
    return [m.__dict__ for m in list_messages(session_id)]


# ------------------------------------------------------------------ 人工审核（HITL）
@app.get(f"{settings.api_prefix}/review/pending")
def pending_reviews(min_level: int = 2):
    """待处理风险事件队列（人工审核台数据源）。"""
    from storage import list_risk_flags
    return [f.__dict__ for f in list_risk_flags(unhandled_only=True, min_level=min_level, limit=100)]


@app.post(f"{settings.api_prefix}/review")
def submit_review(req: ReviewRequest):
    """恢复被 interrupt 挂起的会话。"""
    import graph
    from storage import list_risk_flags, mark_risk_handled

    payload = {"action": req.action}
    if req.action == "override":
        payload["reply"] = req.reply

    result = graph.run_turn("", req.session_id, "", resume_payload=payload)

    for f in list_risk_flags(unhandled_only=True, min_level=2, limit=50):
        if f.session_id == req.session_id:
            mark_risk_handled(f.id, req.reviewer, f"{req.action}: {req.reply[:100]}")

    return result


@app.post(f"{settings.api_prefix}/risk/{{flag_id}}/handle")
def handle_flag(flag_id: int, reviewer: str = "human", note: str = ""):
    from storage import mark_risk_handled
    mark_risk_handled(flag_id, reviewer, note)
    return {"ok": True}


# ================================================================== 临床参数配置（P0 + P1）
# 让医生「可视化调参 / 上传规则 → 校验护栏 → 存草稿 → 试跑与回归 → 发布/回滚」。
# P1 起核心对话引擎（perception.py / graph.py / companion/*）统一读
# risk_rules.get_active()，**发布即生效**、可回滚；草稿与试跑不落库、不影响线上。
def _require_doctor(request: Request) -> dict:
    """最小角色校验：默认放行所有已登录账号；设置 DOCTOR_USERS 后仅放行白名单。

    P0 演示阶段不做强制 RBAC（见文档 4.3）；生产应在 app_user 加 role 字段。
    """
    s = getattr(request.state, "user", None)
    username = (s or {}).get("username", "") or "anonymous"
    allowed = os.getenv("DOCTOR_USERS", "").strip()
    if allowed:
        white = {x.strip() for x in allowed.split(",") if x.strip()}
        if username not in white:
            raise HTTPException(403, f"仅授权医生账号可操作风险规则配置（当前 {username}）")
    return {"username": username, "user_id": (s or {}).get("user_id", "")}


def _cfg_to_csv(cfg: dict) -> str:
    """把配置的词表导出成 CSV（BOM 头保证 Excel 打开中文不乱码）。"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["等级", "关键词"])
    for k in ("imminent", "high", "moderate", "low", "implicit"):
        for kw in cfg.get("patterns", {}).get(k, []):
            w.writerow([k, kw])
    return "\ufeff" + buf.getvalue()


@app.get(f"{settings.api_prefix}/risk-rules")
def risk_rules_overview(request: Request):
    """当前生效配置 + 版本历史概览。"""
    import risk_rules as rr

    _require_doctor(request)
    active, active_ver = rr.get_active()
    return {
        "active_version": active_ver,
        "active_config": active,
        "latest_draft": rr.latest_draft_version(),
        "versions": rr.list_versions(),
        "engine_wired": True,  # P1：引擎已接入，发布后下一轮对话立即生效
    }


@app.get(f"{settings.api_prefix}/risk-rules/template")
def risk_rules_template(request: Request, fmt: str = "csv"):
    """下载模板：csv=词表模板；json=完整配置模板。"""
    import risk_rules as rr

    _require_doctor(request)
    cfg = rr.default_config()
    if fmt == "json":
        return JSONResponse(content=cfg, headers={
            "Content-Disposition": 'attachment; filename="risk_rules_template.json"'})
    return Response(content=_cfg_to_csv(cfg), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="risk_words_template.csv"'})


@app.get(f"{settings.api_prefix}/risk-rules/export")
def risk_rules_export(request: Request, fmt: str = "json"):
    """导出当前生效配置，供医生在此基础上修改后再上传。"""
    import risk_rules as rr

    _require_doctor(request)
    cfg, ver = rr.get_active()
    if fmt == "csv":
        return Response(content=_cfg_to_csv(cfg), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="risk_words_active.csv"'})
    return JSONResponse(content=cfg, headers={
        "Content-Disposition": f'attachment; filename="risk_rules_{ver}.json"'})


@app.get(f"{settings.api_prefix}/risk-rules/versions")
def risk_rules_versions(request: Request):
    import risk_rules as rr

    _require_doctor(request)
    return {"versions": rr.list_versions()}


def _parse_rules_text(text: str, filename: str) -> dict:
    """把上传/粘贴的文本解析成配置对象，按后缀判断 csv/json。

    csv：以当前生效配置为底，增量合并词表；json：完整替换。
    解析或校验失败抛 HTTPException(400)。
    """
    import risk_rules as rr

    text = (text or "").lstrip("\ufeff")
    name = (filename or "").lower()
    looks_json = text.strip().startswith("{")
    if name.endswith(".csv") and not looks_json:
        base, _ = rr.get_active()
        cfg, errs = rr.merge_csv(base, text)
        if errs:
            raise HTTPException(400, "；".join(errs))
    elif name.endswith(".json") or looks_json:
        try:
            cfg = json.loads(text)
        except json.JSONDecodeError:
            raise HTTPException(400, "JSON 解析失败，请检查格式")
    else:
        raise HTTPException(400, "无法识别格式：请用 .csv（等级,关键词）或 .json")
    return cfg


def _commit_draft(cfg: dict, actor: dict, note: str) -> dict:
    """校验护栏并落草稿，返回统一响应体。

    先 normalize 再校验：手写 JSON / CSV 往往只带一两个字段（增量修改），
    直接校验原始对象会因「缺字段」误报；normalize 补齐默认值 + 转换类型后
    校验的才是引擎真正会读到的那份完整配置。
    """
    import risk_rules as rr

    cfg = rr.normalize(cfg)
    ok, errors, warns = rr.validate_config(cfg)
    if not ok:
        raise HTTPException(400, "配置校验未通过：" + "；".join(errors))
    rec = rr.save_draft(cfg, actor["username"], note, errors, warns)
    return {"version": rec["version"], "status": rec["status"],
            "warns": rec["warns"], "created_at": rec["created_at"],
            "message": "已存为草稿，请用 /preview 试跑后再发布"}


@app.post(f"{settings.api_prefix}/risk-rules/upload")
async def risk_rules_upload(request: Request, file: UploadFile = File(...),
                            note: str = Form("")):
    """上传配置文件（multipart）：解析 → 护栏校验 → 存草稿 → 生成版本。不直接生效。"""
    actor = _require_doctor(request)
    raw = await file.read()
    if len(raw) > 2 * 1024 * 1024:
        raise HTTPException(413, "配置文件过大（上限 2MB）")
    text = raw.decode("utf-8-sig", errors="replace")
    cfg = _parse_rules_text(text, file.filename or "")
    return _commit_draft(cfg, actor, note)


@app.post(f"{settings.api_prefix}/risk-rules/upload-text")
def risk_rules_upload_text(req: RiskRulesUploadTextRequest, request: Request):
    """直接粘贴文本上传（不依赖文件对话框）。

    用于 IDE 内置预览浏览器等无法弹出原生文件选择器的环境：
    医生把 CSV/JSON 内容粘进文本框即可，后端走同一套解析与护栏。
    """
    actor = _require_doctor(request)
    cfg = _parse_rules_text(req.content, req.filename)
    return _commit_draft(cfg, actor, req.note)


@app.post(f"{settings.api_prefix}/risk-rules/preview")
def risk_rules_preview(req: RiskRulesPreviewRequest, request: Request):
    """边配边试：用草稿/指定版本跑规则+量表（+可选模型）通道，不落库。"""
    import risk_rules as rr

    _require_doctor(request)
    if req.version:
        cfg = rr.get_version(req.version)
        label = req.version
        if not cfg:
            raise HTTPException(404, f"版本不存在：{req.version}")
    else:
        dv = rr.latest_draft_version()
        if dv:
            cfg, label = rr.get_version(dv), dv
        else:
            cfg, label = rr.get_active()

    cfg = rr.normalize(cfg)
    out = rr.evaluate(cfg, req.text, req.scale_item_scores)

    if req.include_model:
        try:
            from graph import RISK_SYS
            from llm import structured
            from models import RiskAssessment

            ra: RiskAssessment = structured(RiskAssessment, RISK_SYS, f"用户说：{req.text}")
            m_lvl = ["none", "low", "moderate", "high", "imminent"].index(ra.level.value)
            out["channels"]["model"] = {"level": m_lvl, "evidence": ra.evidence or ""}
            out["final_level"] = max(x["level"] for x in out["channels"].values())
            out["route"] = rr.route(cfg, out["final_level"])
            out["would_interrupt"] = out["route"] == "crisis"
        except Exception:  # noqa: BLE001  试跑模型失败不影响确定性通道结果
            out["channels"]["model"] = {"level": 0, "evidence": "模型通道不可用（试跑已忽略）"}

    active_cfg, _ = rr.get_active()
    changes = rr.diff(active_cfg, cfg)
    # 保留 P0 前端卡片读的 diff_vs_active 字符串，新增完整结构化 changes
    brief = "；".join(f"{d['label']} {d['old']}→{d['new']}" for d in changes[:4])
    return {"text": req.text, "config_version": label,
            **out, "changes": changes, "diff_vs_active": brief}


@app.get(f"{settings.api_prefix}/risk-rules/params")
def risk_rules_params(request: Request):
    """参数元数据：前端表单、中文标签、范围、预设、锁定项全由这里驱动。"""
    import risk_rules as rr

    _require_doctor(request)
    return {
        "groups": rr.PARAM_GROUPS,
        "locked": rr.LOCKED_ITEMS,
        "samples": rr.SAMPLE_SENTENCES,
        "presets": {k: {"label": v["label"], "desc": v["desc"], "config": v["config"]}
                    for k, v in rr.presets().items()},
        "level_names": ["none", "low", "moderate", "high", "imminent"],
    }


def _draft_or(req, rr) -> tuple[dict, str]:
    """取「要对比/试跑的目标配置」：优先请求体内联，其次指定版本，最后最新草稿。"""
    if req.config is not None:
        return rr.normalize(req.config), "（当前编辑）"
    if req.version:
        cfg = rr.get_version(req.version)
        if not cfg:
            raise HTTPException(404, f"版本不存在：{req.version}")
        return rr.normalize(cfg), req.version
    dv = rr.latest_draft_version()
    if dv:
        return rr.normalize(rr.get_version(dv) or {}), dv
    cfg, ver = rr.get_active()
    return cfg, ver


@app.post(f"{settings.api_prefix}/risk-rules/visual")
def risk_rules_visual(req: RiskRulesVisualRequest, request: Request):
    """可视化表单保存：整份配置对象 → 同一套护栏 → 落草稿。"""
    actor = _require_doctor(request)
    return _commit_draft(req.config, actor, req.note)


@app.post(f"{settings.api_prefix}/risk-rules/diff")
def risk_rules_diff(req: RiskRulesDiffRequest, request: Request):
    """发布前变更清单：旧值 → 新值；对「放宽」的改动给出警示。"""
    import risk_rules as rr

    _require_doctor(request)
    cfg, label = _draft_or(req, rr)
    if req.against:
        base = rr.get_version(req.against)
        if not base:
            raise HTTPException(404, f"对比版本不存在：{req.against}")
    else:
        base, _ = rr.get_active()
    changes = rr.diff(rr.normalize(base), cfg)
    ok, errors, warns = rr.validate_config(cfg)

    # 「放宽」类改动单独提示：护栏只拦得住越界，拦不住「合法但更松」的调法。
    # 发布前把这些摆到眼前，医生才不会只看到一串数字变化。
    for d in changes:
        if d["path"] in ("patterns.imminent", "patterns.high", "patterns.moderate") \
                and d.get("removed"):
            warns.append(f"{d['label']} 删除了 {len(d['removed'])} 个词（{'、'.join(d['removed'][:5])}），可能漏报")
        if d["path"] == "gates.crisis_min_level" and d["new"] > d["old"]:
            warns.append("危机门槛调高，人工挂起会减少，请确认临床可接受")
        if d["path"] == "scale.max_age_days":
            # 0 = 不限制（无穷大），不能按数值大小直接比较
            def _days(x):
                return float("inf") if not x else x
            if _days(d["new"]) < _days(d["old"]):
                warns.append(f"量表有效期缩短为 {d['new']} 天：超过该天数的量表分不再提供保护，"
                             "用户长期不复测时可能漏报")
            else:
                warns.append("量表有效期延长 / 取消，陈旧分数触发的告警会变多")
        if d["path"] == "flags.min_level" and d["new"] > d["old"]:
            warns.append("审核队列门槛调高，轻度信号将不再进入人工队列（挂起不受影响）")
        if d["path"] in ("multimodal.enabled", "voice.enabled") and d["new"] is False:
            warns.append(f"{d['label']} 已关闭，该通道的风险信号将不再参与判定")
        if d["path"] == "implicit_level" and d["new"] < d["old"]:
            warns.append("告别式/隐喻表达起判等级降低，隐晦风险可能漏报")
    return {"config_version": label, "changes": changes,
            "valid": ok, "errors": errors, "warns": warns}


@app.post(f"{settings.api_prefix}/risk-rules/regression")
def risk_rules_regression(req: RiskRulesRegressionRequest, request: Request):
    """一键回归：预置样例句在「生效版本」与「草稿」下分别判定，标出升级/降级。

    只跑确定性通道（规则 + 量表），不调模型、不落库，秒级返回。
    """
    import risk_rules as rr

    _require_doctor(request)
    cfg, label = _draft_or(req, rr)
    active, active_ver = rr.get_active()
    texts = [s.strip() for s in (req.sentences or
             [x["text"] for x in rr.SAMPLE_SENTENCES]) if s.strip()][:30]
    names = ["none", "low", "moderate", "high", "imminent"]
    rows = []
    for t in texts:
        a = rr.evaluate(active, t, req.scale_item_scores, req.scale_date)
        b = rr.evaluate(cfg, t, req.scale_item_scores, req.scale_date)
        rows.append({
            "text": t,
            "old": {"level": a["final_level"], "level_name": names[a["final_level"]],
                    "route": a["route"], "pattern": a["rule_hit"]["pattern"]},
            "new": {"level": b["final_level"], "level_name": names[b["final_level"]],
                    "route": b["route"], "pattern": b["rule_hit"]["pattern"]},
            "delta": b["final_level"] - a["final_level"],
            "route_changed": a["route"] != b["route"],
        })
    # 「改了门槛但等级没动」同样会改变分流，不能只看等级 delta
    return {"active_version": active_ver, "config_version": label,
            "changed": sum(1 for r in rows if r["delta"] != 0 or r["route_changed"]),
            "rows": rows}


@app.post(f"{settings.api_prefix}/risk-rules/publish/{{version}}")
def risk_rules_publish(version: str, request: Request, reason: str = ""):
    """发布某版本为「生效版本」：下一轮真实对话立即按新参数判定。"""
    import risk_rules as rr

    actor = _require_doctor(request)
    try:
        return rr.publish(version, actor["username"], reason)
    except KeyError:
        raise HTTPException(404, f"版本不存在：{version}") from None
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post(f"{settings.api_prefix}/risk-rules/rollback/{{version}}")
def risk_rules_rollback(version: str, request: Request, reason: str = ""):
    """回滚到指定历史版本。"""
    import risk_rules as rr

    actor = _require_doctor(request)
    try:
        return rr.rollback(version, actor["username"], reason)
    except KeyError:
        raise HTTPException(404, f"版本不存在：{version}") from None
    except ValueError as e:
        # 回滚目标可能是护栏收紧之前存下的老版本，_activate 会再校验一次并拒绝
        raise HTTPException(400, str(e)) from None


# ------------------------------------------------------------------ 每日上报（App 侧）
@app.post(f"{settings.api_prefix}/daily")
def report_daily(req: DailyReportRequest):
    from datetime import date

    import perception
    import storage
    from models import DailyRecord

    day = req.date or date.today().isoformat()
    rec = perception.build_daily_record(req.user_id, day, req.video_uri,
                                        req.transcript, req.narrative,
                                        voice=req.voice.model_dump() if req.voice else None)
    rid = storage.add_daily_record(rec)

    # 多模态通道发现风险 -> 直接落 flag（不等对话）
    lvl, ev = perception.multimodal_risk_signal(rec)
    # 语音语气信号单独再算一次（可能比视频桩函数给出的等级更高）
    if req.voice:
        v_lvl, v_ev = perception.voice_risk_signal(
            req.voice.tone, req.voice.audio_features, req.narrative)
        if v_lvl > lvl:
            lvl, ev = v_lvl, v_ev
    # 「审核队列最低等级」对所有入队路径一致生效，不只是对话路径
    import risk_rules as rr
    min_flag = int((rr.active_config().get("flags", {}) or {}).get("min_level", 1))
    if lvl > 0 and lvl >= min_flag:
        from models import RiskFlag, now_iso
        level_name = ["none", "low", "moderate", "high", "imminent"][lvl]
        storage.add_risk_flag(RiskFlag(
            id=None, user_id=req.user_id, session_id="daily", ts=now_iso(),
            source="multimodal", evidence=ev, level=level_name,
        ))
    return {"id": rid, "record": rec.__dict__, "risk_level": lvl, "risk_evidence": ev}


@app.get(f"{settings.api_prefix}/daily/{{user_id}}")
def daily_of(user_id: str, limit: int = 30):
    from storage import list_daily_records
    return [r.__dict__ for r in list_daily_records(user_id, limit)]


# ------------------------------------------------------------------ 量表
@app.get(f"{settings.api_prefix}/scales")
def list_scales():
    from perception import SCALES
    return {k: {"name": v["name"], "items": v["items"], "max": v["max"]} for k, v in SCALES.items()}


@app.post(f"{settings.api_prefix}/scales")
def submit_scale(req: ScaleSubmitRequest):
    import perception
    import storage

    try:
        sc = perception.score_scale(req.user_id, req.scale_name, req.item_scores, req.date)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    storage.add_scale_score(sc)

    # 量表通道风险硬触发
    # 与对话侧一样带量表日期：回填一份半年前的 3 分不该立刻刷出告警
    from models import RiskFlag, now_iso
    import risk_rules as rr

    lvl, ev = perception.scale_risk_signal(req.scale_name, req.item_scores,
                                           scale_date=sc.date)
    min_flag = int((rr.active_config().get("flags", {}) or {}).get("min_level", 1))
    if lvl >= min_flag and lvl > 0:
        storage.add_risk_flag(RiskFlag(
            id=None, user_id=req.user_id, session_id="scale", ts=now_iso(),
            source="scale_item", evidence=ev,
            level=["none", "low", "moderate", "high", "imminent"][lvl],
        ))
    return {"score": sc.__dict__, "risk_level": lvl, "risk_evidence": ev}


@app.get(f"{settings.api_prefix}/scales/{{user_id}}")
def scales_of(user_id: str, scale_name: str | None = None):
    from storage import list_scale_scores
    return [s.__dict__ for s in list_scale_scores(user_id, scale_name)]


# ------------------------------------------------------------------ 画像 / 概览
@app.get(f"{settings.api_prefix}/profile/{{user_id}}")
def profile_of(user_id: str):
    from memory import render_profile
    from storage import get_profile
    p = get_profile(user_id)
    return {"profile": p.__dict__, "rendered": render_profile(p)}


@app.post(f"{settings.api_prefix}/profile")
def update_profile(req: ProfileUpdate):
    from storage import get_profile, upsert_profile
    p = get_profile(req.user_id)
    if req.nickname is not None:
        p.nickname = req.nickname
    for f in ("personality_traits", "coping_style", "social_support"):
        v = getattr(req, f)
        if v is not None:
            setattr(p, f, v)
    upsert_profile(p)
    return {"ok": True, "profile": p.__dict__}


@app.get(f"{settings.api_prefix}/overview/{{user_id}}")
def overview(user_id: str):
    """用户全景：情绪轨迹 + 量表趋势 + 风险事件 + 最近记录。给前端看板用。"""
    import memory
    import perception
    from storage import (
        get_profile,
        list_daily_records,
        list_risk_flags,
        list_scale_scores,
    )

    profile = get_profile(user_id)
    scales: dict[str, list[dict]] = {}
    for name in ("PHQ-9", "GAD-7", "PSS-4"):
        scales[name] = [s.__dict__ for s in list_scale_scores(user_id, name, limit=30)]

    trend = memory.build_risk_trend(user_id)

    return {
        "user_id": user_id,
        "profile": profile.__dict__,
        "profile_rendered": memory.render_profile(profile),
        "scale_trend": memory.build_scale_trend(user_id),
        "scales": scales,
        "risk_flags": [f.__dict__ for f in list_risk_flags(user_id=user_id, min_level=1, limit=20)],
        "risk_trend": trend,
        "risk_trend_text": memory.render_risk_trend(trend),
        "companion_history": memory.load_companion_context(user_id),
        "daily_records": [r.__dict__ for r in list_daily_records(user_id, limit=14)],
        "hotlines": perception.hotlines(),
    }


@app.get(f"{settings.api_prefix}/traces/{{session_id}}")
def traces(session_id: str):
    from storage import list_traces
    return list_traces(session_id)


@app.get(f"{settings.api_prefix}/trace/events")
def trace_events(request: Request, limit: int = 200, kind: str = ""):
    """结构化事件流（可观测层）。

    返回内存环形缓冲里的最近事件，供界面实时查看中间决策过程：
    情绪融合、三通道判定、最终分级、状态转移、会谈阶段与方案决策、延迟。
    """
    import tracer

    s = getattr(request.state, "user", None)
    items = tracer.recent(limit=limit, kind=kind)
    # 只返回当前登录用户相关事件（session_id 无法直接关联用户时退化为全量）
    if s:
        uid = s["user_id"]
        items = [e for e in items
                 if e.get("user_id") in (None, "", uid)
                 or str(e.get("session_id", "")).startswith("cmp_")
                 or str(e.get("session_id", "")).startswith("ses_")]
    return {"events": items, "log_file": tracer.log_file_today()}


@app.get(f"{settings.api_prefix}/health")
def health():
    return {"ok": True, "llm_provider": settings.llm_provider,
            "checkpointer": settings.checkpointer,
            "require_auth": settings.require_auth}


class EraseRequest(BaseModel):
    user_id: str
    session_id: str
    reason: str = ""
    # 非空时走尾部截断：删除该轮及之后，会话主体保留
    from_turn: int | None = None


@app.post(f"{settings.api_prefix}/privacy/erase")
def privacy_erase(req: EraseRequest, request: Request):
    """整会话擦除（L2）/ 尾部截断擦除（L2.5）。

    鉴权：中间件已保证 body 的 user_id 与登录身份一致；这里再校验
    session.user_id 归属，避免用本人身份擦掉别人的会话（IDOR）。
    from_turn 非空时删除第 from_turn 轮及之后，保留 session 行。
    """
    import erasure

    cur = require_user(request)
    if not cur.get("user_id"):
        raise HTTPException(403, "擦除会话需要登录身份")
    if req.from_turn is not None and not settings.turn_erase_enabled:
        raise HTTPException(403, "尾部截断擦除已关闭")
    try:
        if req.from_turn is not None:
            return erasure.erase_turn(
                req.session_id, req.from_turn, actor=cur["user_id"],
                reason=req.reason, expected_user_id=cur["user_id"])
        return erasure.erase_session(
            req.session_id, actor=cur["user_id"], reason=req.reason,
            level="L2", reset_state=True, profile_policy="clear",
            expected_user_id=cur["user_id"],
        )
    except KeyError:
        raise HTTPException(404, "会话不存在或已擦除")
    except PermissionError:
        raise HTTPException(403, "无权擦除该会话")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.on_event("startup")
def on_startup():
    """建演示账号 + 清理过期 token。失败不影响服务启动。"""
    try:
        import auth as auth_mod

        created = auth_mod.ensure_default_account()
        if created:
            print(f"[auth] 已创建演示账号：{created}（仅首次启动创建）", flush=True)
        expired = auth_mod.purge_expired_tokens()
        if expired:
            print(f"[auth] 清理过期 token {expired} 条", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[auth] 初始化失败（服务继续运行）：{exc}", flush=True)

    # ASR 后台预热：不能同步阻塞 startup —— systemd TimeoutStartUSec=90s，
    # 两个服务进程并发加载 483MB 权重实测可达 147s，同步预热会触发
    # Restart=always 无限重启循环。派发守护线程让服务先就绪。
    def _warm_asr():
        try:
            import asr

            if asr.ASR_ENABLED and asr.asr_available() and asr.model_ready():
                asr.get_model()
                print("[asr] 模型预热完成", flush=True)
        except Exception as exc:  # noqa: BLE001  预热失败不影响服务
            print(f"[asr] 预热失败（服务继续运行）：{exc}", flush=True)

    threading.Thread(target=_warm_asr, daemon=True).start()


# ================================================================== 陪伴会话
_COMPANION_RISK_NUM = {"none": 0, "watch": 1, "high": 3}
_FIVE_LEVELS = ["none", "low", "moderate", "high", "imminent"]


def _companion_meta(st, out: dict) -> dict:
    """把陪伴侧的 3 档/3 通道口径映射成前端进度与判定卡片可读的 meta。

    不伪造陪伴没有的信号：量表通道恒为「未评估」，context_stats 留空。
    """
    bridge = out.get("bridge") or {}
    risk_ch = out.get("risk_channels") or {}
    num = _COMPANION_RISK_NUM.get(out.get("risk_level") or "none", 0)
    ch = {}
    for key, name in (("rule", "规则"), ("model", "模型"),
                      ("multimodal", "多模态"), ("scale", "量表")):
        raw = risk_ch.get(name)
        ch[key] = ({"level": _COMPANION_RISK_NUM.get(raw, 0), "evidence": ""}
                   if raw in _COMPANION_RISK_NUM else
                   {"level": None, "evidence": "未评估"})
    fused = out.get("fused") or {}
    school = bridge.get("school") or st.school
    return {
        "school": school,
        "school_label": ("流派 B（信号驱动节点）" if school == "fy"
                         else "流派 A（声明式方案）"),
        "risk_level": _FIVE_LEVELS[num],
        "risk_evidence": list(getattr(st, "risk_evidence", []) or []),
        "channels": ch,
        "emotion": {"primary_emotion": fused.get("label", ""),
                    "intensity": getattr(st, "last_emotion_intensity", 5.0)},
        "fy_node": bridge.get("fy_node", ""),
        "fy_prev_node": bridge.get("fy_prev_node", ""),
        "node_label": bridge.get("node_label", ""),
        "fy_next_node": bridge.get("next_hint", ""),
        "node_reason": bridge.get("node_reason", ""),
        "hit_rule": bridge.get("hit_rule", ""),
        "cbt_stage": bridge.get("cbt_stage", ""),
        "stage_label": bridge.get("node_label", ""),
        "protocol_name": ("流派 B · fy" if school == "fy" else "当前生效方案"),
        "hotlines": out.get("hotlines") or [],
        "crisis_mode": out.get("phase") == "crisis",
        "bridge_enabled": bool(bridge.get("bridge_enabled")),
        "intensity_source": bridge.get("intensity_source", ""),
        "context_stats": {},
        "companion_bridge": True,
    }


@app.post(f"{settings.api_prefix}/companion/start")
def companion_start(req: CompanionStart):
    """创建一次 5 分钟陪伴会话。"""
    import companion.service as cs
    st = cs.create_session(req.user_id)
    return {"session_id": st.session_id, "phase": st.phase.value,
            "school": st.school}


@app.post(f"{settings.api_prefix}/companion/{{session_id}}/consent")
def companion_consent(session_id: str, req: CompanionConsent):
    """PRD §8 知情同意。三项必填未确认则拒绝开始。"""
    import companion.service as cs
    if session_id not in cs._sessions:
        raise HTTPException(404, "会话不存在")
    if not (req.understood_ai and req.consent_media and req.adult_confirmed):
        raise HTTPException(400, "必须确认全部同意项后方可开始")
    st = cs.set_consent(session_id, req.model_dump())
    return {"ok": True, "phase": st.phase.value}


@app.post(f"{settings.api_prefix}/companion/{{session_id}}/quality")
def companion_quality(session_id: str, req: CompanionQuality):
    """PRD §6.3.2 质量前置检测，返回开场白。"""
    import companion.service as cs
    if session_id not in cs._sessions:
        raise HTTPException(404, "会话不存在")
    st = cs.set_quality(session_id, req.model_dump())
    eng = cs.engine_of(session_id)
    return {
        "phase": st.phase.value,
        "opening": eng.opening_text(),
        "degradation_notes": st.degradation_notes,
    }


@app.post(f"{settings.api_prefix}/companion/{{session_id}}/turn")
def companion_turn(session_id: str, req: CompanionTurn):
    """提交一轮用户回答（文本 + 语音 + 面部），返回 Agent 回复。"""
    import companion.service as cs
    eng = cs.engine_of(session_id)
    if not eng:
        raise HTTPException(404, "会话不存在")

    audio = req.audio.model_dump() if req.audio else None
    if audio:
        audio = audio.get("audio_features") or {}
    face = req.face.model_dump() if req.face else None

    out = eng.respond(req.text, audio=audio, face=face)
    out["elapsed"] = round(eng.s.elapsed, 1)
    out["should_wrap_up"] = eng.s.should_wrap_up()
    if eng.s.risk_level != "none":
        cs.persist_risk(eng.s)
    out["meta"] = _companion_meta(eng.s, out)
    return out


@app.post(f"{settings.api_prefix}/companion/{{session_id}}/school")
def companion_switch_school(session_id: str, req: SchoolSwitchRequest):
    """切换陪伴会话的会谈流派；只改内存态指针，不重置两套引擎各自状态。"""
    import companion.service as cs
    import tracer

    st = cs.get(session_id)
    if not st:
        raise HTTPException(404, "会话不存在")
    old = st.school
    if old == req.school:
        return {"session_id": session_id, "school": old}
    st.school = req.school
    # 与 /api/sessions/{sid}/school 同事件口径，WorkflowProgress 会按最近
    # 一次切换截断旧轨迹，避免串台。
    tracer.log(
        "school.switch", f"会谈流派 {old} → {req.school}",
        session_id=session_id, user_id=st.user_id,
        **{"from": old, "to": req.school}, bridge="companion")
    return {"session_id": session_id, "school": st.school}


@app.get(f"{settings.api_prefix}/companion/{{session_id}}/silence")
def companion_silence(session_id: str):
    """PRD §7.1 静默阶梯：8s 轻提示 / 60s 确认是否结束 / 90s 收尾。

    返回 {prompt, action(none|nudge|confirm|end), idle_sec, phase, elapsed}。
    前端需轮询本接口：action == "end" 时展示结束话术并调用 /finish。
    """
    import companion.service as cs
    eng = cs.engine_of(session_id)
    if not eng:
        raise HTTPException(404, "会话不存在")
    out = eng.silence_check()
    out["elapsed"] = round(eng.s.elapsed, 1)
    return out


@app.get(f"{settings.api_prefix}/companion/{{session_id}}/report")
def companion_report(session_id: str):
    """PRD §9.2/9.3 三层报告（只读，不落库）。"""
    import companion.service as cs
    eng = cs.engine_of(session_id)
    if not eng:
        raise HTTPException(404, "会话不存在")
    return eng.build_report()


@app.post(f"{settings.api_prefix}/companion/{{session_id}}/finish")
def companion_finish(session_id: str):
    """会话收尾：沉淀每日记录 + 更新画像 + 更新风险趋势。

    陪伴会话是唯一输入入口，结束时把这一轮的产出一次性写进所有下游：
    daily_record / risk_flag / user_profile / baseline_emotion。
    幂等，重复调用不会重复落库。
    """
    import companion.service as cs
    if session_id not in cs._sessions:
        raise HTTPException(404, "会话不存在")
    try:
        return cs.finalize_session(session_id)
    except KeyError:
        raise HTTPException(404, "会话不存在") from None


@app.post(f"{settings.api_prefix}/companion/{{session_id}}/abort")
def companion_abort(session_id: str):
    """PRD §6.4 用户中途退出：保存部分快照，友好告别。"""
    import companion.service as cs
    from companion.service import drop
    from companion.state import Phase
    st = cs.get(session_id)
    if not st:
        raise HTTPException(404, "会话不存在")
    st.phase = Phase.ABORTED
    rep = cs.engine_of(session_id).build_report()
    drop(session_id)
    return {"message": "好的，今天先到这里。谢谢你愿意聊这些。", "partial_report": rep}


# 生产构建产物（frontend/dist）存在时直接托管，方便单端口演示
_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _dist.exists():
    app.mount("/", StaticFiles(directory=str(_dist), html=True), name="static")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
