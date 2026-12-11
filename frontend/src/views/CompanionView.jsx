import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api.js'
import WorkflowProgress from './WorkflowProgress.jsx'
import { RISK_META } from '../theme.js'
import VoiceRecorder from '../VoiceRecorder.jsx'
import ReportView from './ReportView.jsx'
import { createFaceSampler, loadFaceModel } from '../faceAnalyzer.js'
import { mediaDiagnosis, explainMediaError } from '../env.js'

const PHASE_LABEL = {
  consent: '知情同意',
  quality: '环境检测',
  opening: '开场',
  main: '对话中',
  closing: '收尾',
  crisis: '危机干预',
  done: '已完成',
}

export default function CompanionView({ userId, refresh, onRisk }) {
  const [step, setStep] = useState('consent') // consent|quality|talking|report
  const [finishResult, setFinishResult] = useState(null)
  const [sid, setSid] = useState('')
  const [phase, setPhase] = useState('consent')
  const [msgs, setMsgs] = useState([])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [voice, setVoice] = useState(null)
  const [voiceKey, setVoiceKey] = useState(0)
  const [elapsed, setElapsed] = useState(0)
  const [report, setReport] = useState(null)
  const [faceReady, setFaceReady] = useState(false)
  const [faceOn, setFaceOn] = useState(false)
  const [quality, setQuality] = useState(null)
  // 会谈进度与判定卡片：数据源是陪伴 turn 返回的 meta + /api/trace/events
  const [live, setLive] = useState(null)
  const [workflowEvents, setWorkflowEvents] = useState([])
  const [workflowProtocol, setWorkflowProtocol] = useState(null)
  const [fyStatus, setFyStatus] = useState(null)
  const [school, setSchool] = useState('fy')
  const [schoolError, setSchoolError] = useState('')
  const [switchingSchool, setSwitchingSchool] = useState(false)
  const [checking, setChecking] = useState(false)
  const [consent, setConsent] = useState({
    understood_ai: false, consent_media: false, adult_confirmed: false,
    audio: true, video: true, data_retention_ok: false,
  })

  const videoRef = useRef(null)
  const draftRef = useRef(null)
  const streamRef = useRef(null)
  const samplerRef = useRef(null)
  const rafRef = useRef(null)
  const timerRef = useRef(null)
  // 静默轮询要在定时器里读最新状态，但不能把 busy/finish 放进依赖
  // （它们每次渲染都变，会让 interval 每秒重建、永远走不到 3s）
  const busyRef = useRef(false)
  const endedRef = useRef(false)
  const finishRef = useRef(null)
  busyRef.current = busy

  // ---------------- 摄像头 ----------------
  const startCamera = useCallback(async () => {
    // 先做安全上下文诊断：非 https 时 navigator.mediaDevices 为 undefined，
    // 直接调用会抛 TypeError（读不到 getUserMedia），而不是有意义的权限错误。
    const diag = mediaDiagnosis()
    if (!diag.ok) {
      setErr(`⚠️ ${diag.reason}\n${diag.fix}`)
      setStep('talking') // 降级为纯文本模式，不阻断会话
      return false
    }
    try {
      const s = await navigator.mediaDevices.getUserMedia({
        video: { width: 640, height: 480, facingMode: 'user' },
      })
      streamRef.current = s
      if (videoRef.current) {
        videoRef.current.srcObject = s
        await videoRef.current.play()
      }
      return true
    } catch (e) {
      setErr(`${explainMediaError(e, '摄像头')}（将降级为纯语音模式）`)
      return false
    }
  }, [])

  const stopCamera = useCallback(() => {
    if (rafRef.current) cancelAnimationFrame(rafRef.current)
    rafRef.current = null
    streamRef.current?.getTracks().forEach((t) => t.stop())
    streamRef.current = null
    setFaceOn(false)
  }, [])

  useEffect(() => () => stopCamera(), [stopCamera])

  // ---------------- 开始会话 ----------------
  const begin = async () => {
    setErr('')
    setBusy(true)
    try {
      const r = await api.companionStart(userId)
      setSid(r.session_id)
      if (r.school) setSchool(r.school)
      setLive(null)
      const c = await api.companionConsent(r.session_id, consent)
      setPhase(c.phase)
      setStep('quality')
      loadFaceModel().then(() => setFaceReady(true)).catch(() => setFaceReady(false))
    } catch (e) {
      setErr(String(e.message || e))
    } finally {
      setBusy(false)
    }
  }

  // ---------------- 环境质检（PRD §6.3.2） ----------------
  const runQuality = async () => {
    setChecking(true)
    setErr('')
    const ok = consent.video && (await startCamera())
    let q = { face_visible: false, single_person: true, low_light: false,
              multi_person: false, brightness: null }
    if (ok && faceReady) {
      samplerRef.current = createFaceSampler()
      const t0 = performance.now()
      await new Promise((res) => {
        const tick = () => {
          samplerRef.current.sample(videoRef.current)
          if (performance.now() - t0 > 2000) return res()
          rafRef.current = requestAnimationFrame(tick)
        }
        tick()
      })
      const s = samplerRef.current.finish()
      q = {
        face_visible: s.face_detected,
        single_person: !s.quality.multi_person,
        low_light: s.quality.low_light,
        multi_person: s.quality.multi_person,
        brightness: s.quality.brightness,
      }
      setQuality(s.quality)
      samplerRef.current.reset()
    }
    try {
      const r = await api.companionQuality(sid, q)
      setPhase(r.phase)
      setMsgs([{ role: 'assistant', content: r.opening }])
      setStep('talking')
      if (ok) setFaceOn(true)
    } catch (e) {
      setErr(String(e.message || e))
    } finally {
      setChecking(false)
    }
  }

  const skipQuality = async () => {
    setErr('')
    try {
      const r = await api.companionQuality(sid, {
        face_visible: false, single_person: true, low_light: false,
        multi_person: false,
      })
      setPhase(r.phase)
      setMsgs([{ role: 'assistant', content: r.opening }])
      setStep('talking')
    } catch (e) {
      setErr(String(e.message || e))
    }
  }

  // ---------------- 计时（PRD §6.1） ----------------
  useEffect(() => {
    if (step !== 'talking') return
    timerRef.current = setInterval(() => setElapsed((s) => s + 1), 1000)
    return () => clearInterval(timerRef.current)
  }, [step])

  // 面部采样循环
  useEffect(() => {
    if (step !== 'talking' || !faceOn || !faceReady) return
    if (!samplerRef.current) samplerRef.current = createFaceSampler()
    const tick = () => {
      samplerRef.current.sample(videoRef.current)
      rafRef.current = requestAnimationFrame(tick)
    }
    tick()
    return () => {
      if (rafRef.current) cancelAnimationFrame(rafRef.current)
      rafRef.current = null
    }
  }, [step, faceOn, faceReady])

  // ---------------- 发送一轮 ----------------
  const send = async () => {
    if (busy) return
    const userText = draftRef.current?.value?.trim()
    if (!userText) return
    setBusy(true)
    setErr('')

    const faceSnap = faceOn && samplerRef.current ? samplerRef.current.finish() : null
    if (samplerRef.current) samplerRef.current.reset()

    const thisVoice = voice
    setMsgs((m) => [...m, { role: 'user', content: userText, voice: thisVoice }])
    draftRef.current.value = ''

    try {
      const r = await api.companionTurn(sid, {
        text: userText,
        audio: thisVoice
          ? { audio_features: thisVoice.audio_features, tone: thisVoice.tone,
              tone_reason: thisVoice.tone_reason, summary: thisVoice.summary }
          : null,
        face: faceSnap,
      })
      setPhase(r.phase)
      if (r.meta) setLive(r.meta)
      setMsgs((m) => [...m, { role: 'assistant', content: r.reply }])
      setVoice(null)
      setVoiceKey((k) => k + 1)
      await loadWorkflowState()
      // 陪伴会话是 cmp_*，不写 session 表，顶部徽章只能靠这里上报
      onRisk?.(r.risk_level || '')
      if (r.should_finish) await finish()
    } catch (e) {
      setErr(String(e.message || e))
    } finally {
      setBusy(false)
    }
  }

  // 与 ChatView 同口径：进度条只读事件流，不推断阶段。
  const loadWorkflowState = useCallback(async () => {
    const [protocolData, eventData, fyData] = await Promise.all([
      api.protocol().catch(() => null),
      api.traceEvents(500).catch(() => ({ events: [] })),
      api.fyStatus().catch(() => null),
    ])
    if (protocolData) setWorkflowProtocol(protocolData)
    if (fyData) setFyStatus(fyData)
    setWorkflowEvents(eventData?.events || [])
  }, [])

  useEffect(() => { if (sid) loadWorkflowState() }, [sid, loadWorkflowState])

  const switchSchool = async (nextSchool) => {
    if (!sid || nextSchool === school || switchingSchool) return
    setSwitchingSchool(true)
    setSchoolError('')
    try {
      const r = await api.companionSwitchSchool(sid, nextSchool)
      setSchool(r.school || nextSchool)
      setLive(null)
      await loadWorkflowState()
    } catch (e) {
      setSchoolError(`流派切换失败：${e.message || e}`)
    } finally {
      setSwitchingSchool(false)
    }
  }

  const finish = async () => {
    stopCamera()
    if (timerRef.current) clearInterval(timerRef.current)
    try {
      // 收尾而非只读报告：后端会同时沉淀每日记录、更新画像与风险趋势
      const r = await api.companionFinish(sid)
      setFinishResult(r)
      setReport(r.report)
      setStep('report')
      refresh?.()
    } catch (e) {
      setErr(String(e.message || e))
    }
  }
  finishRef.current = finish

  // ---------------- 静默收尾（PRD §7.1） ----------------
  // 收尾不再由"满 4 轮"触发：轮询后端静默阶梯，
  // 60s 未回复先确认一次，再过 30s 仍无回复才由后端给出结束话术。
  useEffect(() => {
    if (step !== 'talking' || !sid) return
    endedRef.current = false
    const tick = async () => {
      if (busyRef.current || endedRef.current) return
      let r
      try {
        r = await api.companionSilence(sid)
      } catch {
        return // 一次探活失败不该打断正在进行的对话
      }
      if (!r || !r.prompt) return
      if (r.action === 'end') {
        endedRef.current = true
        setMsgs((m) => [...m, { role: 'assistant', content: r.prompt }])
        await finishRef.current?.()
        return
      }
      // 同一句提示只插一次，否则轮询会把它刷成一串
      setMsgs((m) =>
        m.some((x) => x.content === r.prompt)
          ? m
          : [...m, { role: 'assistant', content: r.prompt, isNudge: true }]
      )
    }
    const id = setInterval(tick, 3000)
    return () => clearInterval(id)
  }, [step, sid])

  const onVoiceResult = useCallback((r) => {
    setVoice(r)
    if (r.text && draftRef.current) {
      draftRef.current.value = draftRef.current.value
        ? `${draftRef.current.value} ${r.text}` : r.text
    }
  }, [])

  const allChecked =
    consent.understood_ai && consent.consent_media && consent.adult_confirmed

  // ---------------- 渲染 ----------------
  if (step === 'report' && report) {
    return (
      <ReportView
        report={report}
        finishResult={finishResult}
        onRestart={() => {
          setStep('consent'); setMsgs([]); setReport(null)
          setFinishResult(null); setElapsed(0); setSid(''); setLive(null)
          onRisk?.('none')
        }}
      />
    )
  }

  const turnCount = msgs.filter((m) => m.role === 'user').length

  return (
    <div className={step === 'talking' ? 'cmp has-side' : 'cmp'}>
      {(step === 'quality' || step === 'talking') && (
        <div className="cmp-video">
          <video ref={videoRef} muted playsInline />
          {!faceOn && (
            <div className="cmp-video-off">
              摄像头未开启{faceReady ? '' : '（模型加载中）'}
            </div>
          )}
          {quality && faceOn && (
            <div className="cmp-quality">
              人脸 {Math.round((quality.face_ratio || 0) * 100)}%
              {quality.low_light && <span className="chip warn">光线偏暗</span>}
              {quality.multi_person && <span className="chip danger">多人入镜</span>}
            </div>
          )}
        </div>
      )}

      <div className="cmp-main">
        {step === 'consent' && (
          <div className="card">
            <h3>开始前，请先确认</h3>
            <p className="muted small">
              本工具是一款 AI 情绪陪伴助手，通过分析你的语音和表情提供情绪状态参考，
              <b>不能替代专业心理咨询或医疗诊断</b>。
              如果你正经历持续的情绪困扰，建议寻求专业帮助。
            </p>
            <label className="chk">
              <input type="checkbox" checked={consent.understood_ai}
                onChange={(e) => setConsent({ ...consent, understood_ai: e.target.checked })} />
              <span>我已了解这是 AI 工具，不是医疗/心理咨询服务</span>
            </label>
            <label className="chk">
              <input type="checkbox" checked={consent.consent_media}
                onChange={(e) => setConsent({ ...consent, consent_media: e.target.checked })} />
              <span>我同意采集我的语音与面部表情用于情绪分析</span>
            </label>
            <label className="chk">
              <input type="checkbox" checked={consent.adult_confirmed}
                onChange={(e) => setConsent({ ...consent, adult_confirmed: e.target.checked })} />
              <span>我已成年（或已获得监护人同意）</span>
            </label>
            <label className="chk">
              <input type="checkbox" checked={consent.data_retention_ok}
                onChange={(e) => setConsent({ ...consent, data_retention_ok: e.target.checked })} />
              <span className="muted">（可选）同意匿名化数据用于产品优化</span>
            </label>
            <div className="row">
              <button className="btn primary" disabled={!allChecked || busy} onClick={begin}>
                {busy ? '准备中…' : '我同意，开始'}
              </button>
              {!allChecked && <span className="muted small">请先勾选前三项</span>}
            </div>
            <p className="muted small">
              面部画面仅在本地实时分析，<b>不会上传原始视频</b>，只上传表情特征数值。
            </p>
          </div>
        )}

        {step === 'quality' && (
          <div className="card">
            <h3>环境检测</h3>
            <p className="muted small">
              请面向摄像头，确保光线充足、画面中只有你一人。检测约 2 秒。
            </p>
            <div className="row">
              <button className="btn primary" onClick={runQuality} disabled={checking}>
                {checking ? '检测中…' : '开始检测并进入对话'}
              </button>
              <button className="btn ghost" onClick={skipQuality}>
                跳过（纯语音模式）
              </button>
            </div>
            {!faceReady && (
              <p className="muted small">
                面部模型加载中或加载失败，可跳过使用纯语音模式。
              </p>
            )}
          </div>
        )}

        {step === 'talking' && (
          <>
            <div className="cmp-head">
              <span className="badge subtle">{PHASE_LABEL[phase] || phase}</span>
              <span className="muted small">{fmt(elapsed)} / 5:00</span>
              <span className="muted small">第 {turnCount + 1} 轮</span>
              <button className="btn tiny ghost" onClick={finish}>结束并查看小结</button>
            </div>

            <div className="cmp-msgs">
              {msgs.map((m, i) => (
                <div key={i} className={`msg ${m.role}`}>
                  <div className="bubble">{m.content}</div>
                  {m.voice && (
                    <div className="msg-meta small">🎙 {m.voice.tone || '语音'}</div>
                  )}
                  {m.isNudge && <div className="msg-meta small">静默提示</div>}
                </div>
              ))}
              {busy && <div className="msg assistant"><div className="bubble">…</div></div>}
            </div>

            <div className="composer">
              <VoiceRecorder key={voiceKey} onResult={onVoiceResult}
                onError={(m) => setErr(m)} />
              <textarea ref={draftRef} placeholder="说点什么…（Enter 发送）"
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() }
                }} />
              <button className="btn primary" onClick={send} disabled={busy}>
                {busy ? '思考中…' : '发送'}
              </button>
            </div>
          </>
        )}

        {err && <div className="voice-err">{err}</div>}
      </div>

      {step === 'talking' && (
        <aside className="side">
          <WorkflowProgress
            live={live}
            protocol={workflowProtocol}
            fyStatus={fyStatus}
            events={workflowEvents}
            sessionId={sid}
            school={school}
            onSchoolChange={switchSchool}
            switching={switchingSchool}
            error={schoolError}
          />
          <div className="card">
            <h3>本轮实时判定</h3>
            {!live && <p className="muted">发送一轮后显示</p>}
            {live && (
              <>
                <div className="kv">
                  <span>风险等级</span>
                  <strong style={{ color: (RISK_META[live.risk_level] || RISK_META.none).color }}>
                    {(RISK_META[live.risk_level] || RISK_META.none).label}
                  </strong>
                </div>
                <div className="kv"><span>会谈流派</span><strong>{live.school_label}</strong></div>
                <div className="kv">
                  <span>{live.school === 'fy' ? '当前节点' : '会谈阶段'}</span>
                  <strong>{live.node_label || live.cbt_stage || '-'}</strong>
                </div>
                {live.school === 'fy' && (
                  <>
                    <div className="kv">
                      <span>节点转移</span>
                      <strong>{live.fy_prev_node || '入口'} → {live.fy_node || '本轮未推进'}</strong>
                    </div>
                    {live.node_reason && (
                      <div className="kv"><span>路由原因</span><strong>{live.node_reason}</strong></div>
                    )}
                    {live.hit_rule && (
                      <div className="kv"><span>命中规则</span><strong>{live.hit_rule}</strong></div>
                    )}
                  </>
                )}
                <div className="kv"><span>情绪强度</span><strong>{live.emotion?.intensity ?? '-'}/10</strong></div>
                {live.intensity_source && (
                  <p className="workflow-footnote">
                    强度来源：{live.intensity_source === 'llm_emotion'
                      ? '上一轮陪伴 LLM 情绪输出（与回复同一次调用）' : '默认值（首轮）'}。
                  </p>
                )}
              </>
            )}
          </div>

          {live?.channels && (
            <div className="card">
              <h3>风险通道（陪伴侧口径）</h3>
              {Object.entries(live.channels).map(([k, v]) => {
                const lvl = v?.level == null ? null
                  : ['none', 'low', 'moderate', 'high', 'imminent'][v.level]
                const meta = lvl ? RISK_META[lvl] : null
                return (
                  <div className="channel" key={k}>
                    <span className="chan-name">
                      {k === 'rule' ? '规则' : k === 'model' ? '模型'
                        : k === 'multimodal' ? '多模态' : '量表'}
                    </span>
                    <span className="chip" style={meta ? { color: meta.color, background: meta.bg } : undefined}>
                      {meta ? meta.label : '未评估'}
                    </span>
                    <span className="chan-ev">
                      {v?.evidence || (meta ? '' : '陪伴会话不接该通道')}
                    </span>
                  </div>
                )
              })}
              {live.risk_evidence?.length > 0 && (
                <div className="evidence">
                  <b>证据（已写入 risk_flag）</b>
                  <ul>{live.risk_evidence.map((e, i) => <li key={i}>{e}</li>)}</ul>
                </div>
              )}
            </div>
          )}

          {live?.crisis_mode && live.hotlines?.length > 0 && (
            <div className="card crisis">
              <h3>⚠ 危机干预已触发</h3>
              <ul className="hotlines">
                {live.hotlines.map((h) => (
                  <li key={h.number}><span>{h.name}</span><b>{h.number}</b></li>
                ))}
              </ul>
            </div>
          )}

          <p className="workflow-footnote">
            陪伴会话保留知情同意、环境检测、音视频采集、静默收尾与三层报告；
            流式回复、逐轮擦除、人工审核放行、病人模拟与会话选择器属于文字对话链路，此处不适用。
          </p>
        </aside>
      )}
    </div>
  )
}

function fmt(s) {
  const m = Math.floor(s / 60)
  return `${m}:${String(s % 60).padStart(2, '0')}`
}
