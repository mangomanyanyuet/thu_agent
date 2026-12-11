import { useCallback, useEffect, useRef, useState } from 'react'
import { api, streamChat } from '../api.js'
import { EMOTION_META, RISK_META, STAGE_LABEL } from '../theme.js'
import WorkflowProgress from './WorkflowProgress.jsx'

export default function ChatView({ userId, sessionId, sessions = [], ensureSession, refresh, onRisk, initial }) {
  const streamingRef = useRef(false) // 流式输出中：禁止历史快照覆盖本地气泡
  const seededRef = useRef(null)     // 已自动发过的首句 key（StrictMode 下防重复）
  const [messages, setMessages] = useState([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [live, setLive] = useState(null) // 本轮的风险/情绪元数据
  const [pending, setPending] = useState(null) // 待人工审核
  const [reviewText, setReviewText] = useState('')
  const [err, setErr] = useState('')
  const [workflowProtocol, setWorkflowProtocol] = useState(null)
  const [workflowEvents, setWorkflowEvents] = useState([])
  const [fyStatus, setFyStatus] = useState(null)
  // schoolChoice 绑定 sid：切到另一个会话时自动失效，回落到会话/后端 meta。
  const [schoolChoice, setSchoolChoice] = useState({ sid: '', school: '' })
  const [activeSid, setActiveSid] = useState(sessionId)
  const [switchingSchool, setSwitchingSchool] = useState(false)
  const [schoolError, setSchoolError] = useState('')
  // L2.5 尾部截断：待确认的起始轮号 / 处理中 / 反馈
  const [turnCut, setTurnCut] = useState(null)
  const [turnCutBusy, setTurnCutBusy] = useState(false)
  const [turnCutMsg, setTurnCutMsg] = useState('')
  const listRef = useRef(null)

  const currentSid = activeSid || sessionId
  const sessionSchool = (sessions || []).find((s) => s.id === currentSid)?.school || ''
  const chosenSchool = schoolChoice.sid === currentSid ? schoolChoice.school : ''
  const school = chosenSchool || live?.school || sessionSchool || ''

  useEffect(() => { setActiveSid(sessionId) }, [sessionId])

  // 病人模拟（测试用可选项）。sim === null 表示后端未开启，面板不显示。
  const [sim, setSim] = useState(null)
  const [simCfg, setSimCfg] = useState({
    style: 'guarded', severity: 5, turns: 6, auto_review: 'approve',
  })
  const [simBusy, setSimBusy] = useState(false)
  const [simOut, setSimOut] = useState(null)

  const loadMessages = useCallback(async (sid) => {
    if (!sid) { setMessages([]); return }
    const rows = await api.messages(sid)
    if (streamingRef.current) return // 流式输出中，别用历史快照盖掉正在生成的气泡
    setMessages(
      rows.map((r) => ({
        id: r.id,
        role: r.role,
        content: r.content,
        emotion: r.emotion,
        risk_level: r.risk_level,
      }))
    )
  }, [])

  useEffect(() => {
    loadMessages(sessionId)
  }, [sessionId, loadMessages])

  const loadWorkflowState = useCallback(async (sid) => {
    if (!sid) { setWorkflowEvents([]); return }
    const [protocolData, eventData, fyData] = await Promise.all([
      api.protocol().catch(() => null),
      api.traceEvents(500).catch(() => ({ events: [] })),
      api.fyStatus().catch(() => null),
    ])
    if (protocolData) setWorkflowProtocol(protocolData)
    if (fyData) setFyStatus(fyData)
    setWorkflowEvents(eventData?.events || [])
  }, [])

  useEffect(() => {
    loadWorkflowState(currentSid)
  }, [currentSid, loadWorkflowState])

  // 从首页点推荐话题/直接输入进来：历史加载完后自动把首句流式发出。
  // 统一使用 ensureSession() 返回的 sid，避免会话刚创建时 state 未更新导致加载和发送落在两个 session 上。
  useEffect(() => {
    if (!initial?.text) return
    let cancelled = false
    ;(async () => {
      try {
        const sid = await ensureSession(school)
        setActiveSid(sid)
        await loadMessages(sid)
        if (cancelled || seededRef.current === initial.key) return
        seededRef.current = initial.key
        await send(initial.text, initial.voice, sid)
      } catch (e) {
        if (!cancelled) setErr(String(e.message || e))
      }
    })()
    return () => { cancelled = true }
  }, [initial?.key])

  useEffect(() => {
    // 403 说明后端关掉了病人模拟 —— 这是**可选项**，不开启就不该出现在界面上
    api.simProfiles().then(setSim).catch(() => setSim(null))
  }, [])

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: 'smooth' })
  }, [messages, live])

  const send = async (overrideText, overrideVoice, overrideSid) => {
    const text = (overrideText ?? input).trim()
    if (!text || busy) return
    const sid = overrideSid || await ensureSession(school)
    setActiveSid(sid)
    const thisVoice = overrideVoice ?? null // 兼容旧入口；文字版不产生语音特征
    streamingRef.current = true
    setBusy(true)
    setInput('')
    setLive(null)
    setPending(null)
    setErr('')
    setMessages((m) => [...m, { role: 'user', content: text }])

    let reply = ''
    setMessages((m) => [...m, { role: 'assistant', content: '', streaming: true }])

    try {
      await streamChat({ userId, sessionId: sid, text, voice: thisVoice }, {
        onMeta: (meta) => {
          setLive(meta)
          // 后端 meta 是流派的事实来源：纠正本地选择，避免切换失败时界面误判。
          if (meta.school === 'cbt' || meta.school === 'fy') {
            setSchoolChoice({ sid, school: meta.school })
          }
          // 上报给顶部徽章：危机轮会被 interrupt 挂起，收尾节点不执行，
          // 光靠刷新 session.last_risk 不保证及时
          onRisk?.(meta.risk_level || '')
          if (meta.interrupted) setPending(meta.pending_review)
        },
        onDelta: (t) => {
          reply += t
          setMessages((m) => {
            const next = [...m]
            next[next.length - 1] = { ...next[next.length - 1], content: reply }
            return next
          })
        },
        onDone: () => {
          setMessages((m) => {
            const next = [...m]
            next[next.length - 1] = { ...next[next.length - 1], streaming: false }
            return next
          })
          refresh?.()
          loadWorkflowState(sid).catch(() => {})
        },
      })
    } catch (e) {
      setMessages((m) => [
        ...m.slice(0, -1),
        { role: 'assistant', content: `请求失败：${e.message}` },
      ])
    } finally {
      streamingRef.current = false
      setBusy(false)
    }
  }

  // ---------------- 病人模拟：让 Agent 扮演来访者自动接话 ----------------
  const runSim = async (oneTurn) => {
    const sid = await ensureSession(school)
    setActiveSid(sid)
    setSimBusy(true)
    setErr('')
    setSimOut(null)
    setPending(null)
    setLive(null)
    try {
      const payload = {
        user_id: userId,
        session_id: sid,
        style: simCfg.style,
        severity: Number(simCfg.severity),
        turns: Number(simCfg.turns) || 6,
        auto_review: simCfg.auto_review,
      }
      const out = oneTurn ? await api.simTurn(payload) : await api.simRun(payload)
      const last = oneTurn
        ? out
        : (out.transcript || [])[out.transcript.length - 1]
      if (last) {
        setLive(last)
        if (last.school === 'cbt' || last.school === 'fy') {
          setSchoolChoice({ sid, school: last.school })
        }
        onRisk?.(last.risk_level || '')
        if (last.interrupted && last.pending_review) setPending(last.pending_review)
      }
      if (!oneTurn) setSimOut(out)
      await loadMessages(sid)
      refresh?.()
      loadWorkflowState(sid).catch(() => {})
    } catch (e) {
      setErr(String(e.message || e))
    } finally {
      setSimBusy(false)
    }
  }

  const submitReview = async (action) => {
    const sid = await ensureSession(school)
    setActiveSid(sid)
    const res = await api.submitReview({
      session_id: sid,
      action,
      reply: reviewText,
      reviewer: 'web-reviewer',
    })
    setPending(null)
    setLive(res)
    if (action === 'override' && reviewText) {
      setMessages((m) => {
        const next = [...m]
        next[next.length - 1] = { ...next[next.length - 1], content: reviewText }
        return next
      })
    }
    setReviewText('')
    refresh?.()
    loadWorkflowState(sid).catch(() => {})
  }

  const switchSchool = async (nextSchool) => {
    if (nextSchool !== 'cbt' && nextSchool !== 'fy') return
    if (nextSchool === school || switchingSchool) return
    setSwitchingSchool(true)
    setSchoolError('')
    try {
      const sid = currentSid || await ensureSession(nextSchool)
      setActiveSid(sid)
      const res = await api.switchSessionSchool(sid, nextSchool, userId)
      setSchoolChoice({ sid, school: res.school || nextSchool })
      try { localStorage.setItem('mt_school', nextSchool) } catch { /* 隐私模式下忽略 */ }
      setLive(null)
      setPending(null)
      setWorkflowEvents([])
      await loadWorkflowState(sid)
      refresh?.()
    } catch (e) {
      setSchoolError(`流派切换失败：${e.message || e}`)
    } finally {
      setSwitchingSchool(false)
    }
  }

  // 轮号 = 第 n 条 user 消息，与后端 message / checkpoint.turn 口径一致
  let userTurn = 0
  const turnNos = messages.map((m) => (m.role === 'user' ? ++userTurn : null))

  const doTurnCut = async (n) => {
    if (!sessionId || turnCutBusy) return
    setTurnCutBusy(true); setTurnCutMsg('')
    try {
      const out = await api.eraseSession(userId, sessionId, 'UI 尾部截断', n)
      setTurnCutMsg(`已回退到第 ${out.kept_turns} 轮（原有 ${out.total_turns} 轮）`)
      setTurnCut(null)
      await loadMessages(sessionId)
      await loadWorkflowState(sessionId)
      refresh?.()
    } catch (e) {
      setTurnCutMsg(`截断失败：${String(e.message || e)}`)
    } finally {
      setTurnCutBusy(false)
    }
  }

  const risk = live ? RISK_META[live.risk_level] || RISK_META.none : null
  const emo = live?.emotion?.primary_emotion ? EMOTION_META[live.emotion.primary_emotion] : null

  return (
    <div className="chat-layout">
      <section className="chat-main">
        {turnCut != null && (
          <div className="turn-cut-warn">
            <span>
              将删除第 <b>{turnCut}</b> 轮及之后的全部病人陈述与 agent 回答，
              并重置节点状态、重算每日记录。会话本身保留。
            </span>
            <button className="btn tiny danger" disabled={turnCutBusy}
              onClick={() => doTurnCut(turnCut)}>
              {turnCutBusy ? '处理中…' : '确认截断'}
            </button>
            <button className="btn tiny ghost" onClick={() => setTurnCut(null)}>取消</button>
          </div>
        )}
        {turnCutMsg && <div className="turn-cut-msg">{turnCutMsg}</div>}
        <div className="msg-list" ref={listRef}>
          {messages.length === 0 && (
            <div className="empty">
              试着说一句今天的状态，例如「最近工作压力好大，晚上睡不着」。
              <br />
              也可以试试输入包含风险的表达（如「已经写好遗书」），观察危机分支与人工审核流程。
            </div>
          )}
          {messages.map((m, i) => (
            <div key={i} className={`msg ${m.role}`}>
              <div className="bubble">
                {m.content}
                {m.streaming && <span className="caret" />}
              </div>
              {m.role === 'user' && (
                <div className="msg-meta">
                  {turnNos[i] != null && (
                    <button className="turn-cut"
                      title={`删除第 ${turnNos[i]} 轮及之后的所有轮次`}
                      onClick={() => setTurnCut(turnNos[i])}>
                      第 {turnNos[i]} 轮 · 从此轮起删除
                    </button>
                  )}
                  {m.emotion && EMOTION_META[m.emotion] && (
                    <span>{EMOTION_META[m.emotion].emoji} {EMOTION_META[m.emotion].label}</span>
                  )}
                  {m.risk_level && m.risk_level !== 'none' && (
                    <span style={{ color: RISK_META[m.risk_level].color }}>
                      风险 {RISK_META[m.risk_level].label}
                    </span>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>

        <div className="composer">
          <textarea
            value={input}
            placeholder="输入你想说的话…（Enter 发送，Shift+Enter 换行）"
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                send()
              }
            }}
          />
          <button className="btn primary" onClick={() => send()} disabled={busy || !input.trim()}>
            {busy ? '思考中…' : '发送'}
          </button>
        </div>
        {err && <div className="voice-err">{err}</div>}
      </section>

      <aside className="side">
        <WorkflowProgress
          live={live}
          protocol={workflowProtocol}
          fyStatus={fyStatus}
          events={workflowEvents}
          sessionId={currentSid}
          school={school}
          onSchoolChange={switchSchool}
          switching={switchingSchool}
          error={schoolError}
        />
        <div className="card">
          <h3>本轮实时判定</h3>
          {!live && <p className="muted">发送一条消息后显示</p>}
          {live && (
            <>
              <div className="kv">
                <span>风险等级</span>
                <strong style={{ color: risk.color }}>{risk.label}</strong>
              </div>
              {emo && (
                <div className="kv">
                  <span>情绪</span>
                  <strong>
                    {emo.emoji} {emo.label} · 强度 {live.emotion.intensity}/10
                  </strong>
                </div>
              )}
              <div className="kv">
                <span>会谈流派</span>
                <strong>{live.school_label || (school === 'fy' ? '流派 B（信号驱动节点）' : '流派 A（声明式方案）')}</strong>
              </div>
              <div className="kv">
                <span>会谈方案</span>
                <strong>{live.protocol_name || '默认方案'}</strong>
              </div>
              <div className="kv">
                <span>{school === 'fy' ? '当前节点' : '会谈阶段'}</span>
                <strong>{live.stage_label || (school === 'fy' ? live.node_label : STAGE_LABEL[live.cbt_stage]) || live.cbt_stage || '-'}</strong>
              </div>
              {school === 'fy' && (
                <>
                  <div className="kv">
                    <span>节点转移</span>
                    <strong>{live.fy_prev_node || '入口'} → {live.fy_node || '本轮未推进'}</strong>
                  </div>
                  {live.fy_next_node && (
                    <div className="kv">
                      <span>建议下一节点</span>
                      <strong>{live.fy_next_node}</strong>
                    </div>
                  )}
                  {live.node_reason && (
                    <div className="kv">
                      <span>路由原因</span>
                      <strong>{live.node_reason}</strong>
                    </div>
                  )}
                </>
              )}
              <div className="kv">
                <span>上下文占用</span>
                <strong>{live.context_stats?.usage_pct ?? 0}% (~{live.context_stats?.approx_tokens ?? 0} tok)</strong>
              </div>
            </>
          )}
        </div>

        {live?.channels && (
          <div className="card">
            <h3>三通道检测（取并集升级）</h3>
            {Object.entries(live.channels).map(([k, v]) => {
              const lvl = ['none', 'low', 'moderate', 'high', 'imminent'][v?.level ?? 0]
              const meta = RISK_META[lvl]
              return (
                <div className="channel" key={k}>
                  <span className="chan-name">
                    {k === 'rule' ? '规则' : k === 'model' ? '模型' : k === 'multimodal' ? '多模态' : '量表'}
                  </span>
                  <span className="chip" style={{ color: meta.color, background: meta.bg }}>
                    {meta.label}
                  </span>
                  <span className="chan-ev">{v?.evidence || '—'}</span>
                </div>
              )
            })}
            {live.risk_evidence?.length > 0 && (
              <div className="evidence">
                <b>证据（已写入 risk_flag，永不压缩）</b>
                <ul>
                  {live.risk_evidence.map((e, i) => (
                    <li key={i}>{e}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}

        {live?.crisis_mode && live.hotlines?.length > 0 && (
          <div className="card crisis">
            <h3>⚠ 危机干预已触发</h3>
            <p className="muted">会话已挂起等待人工审核。以下是推送给用户的求助渠道：</p>
            <ul className="hotlines">
              {live.hotlines.map((h) => (
                <li key={h.number}>
                  <span>{h.name}</span>
                  <b>{h.number}</b>
                </li>
              ))}
            </ul>
          </div>
        )}

        {pending && (
          <div className="card review">
            <h3>🛑 等待人工审核</h3>
            <p className="muted">{pending.message}</p>
            <div className="kv">
              <span>风险</span>
              <strong style={{ color: RISK_META[pending.risk_level]?.color }}>
                {RISK_META[pending.risk_level]?.label}
              </strong>
            </div>
            <textarea
              placeholder="改写回复（可选，用于 override）"
              value={reviewText}
              onChange={(e) => setReviewText(e.target.value)}
            />
            <div className="row">
              <button className="btn primary" onClick={() => submitReview('approve')}>
                确认放行
              </button>
              <button className="btn" onClick={() => submitReview('override')} disabled={!reviewText}>
                改写并放行
              </button>
              <button className="btn ghost" onClick={() => submitReview('reject')}>
                拒绝
              </button>
            </div>
          </div>
        )}

        {sim && (
          <div className="card sim">
            <h3>🧪 病人模拟（测试）</h3>
            <p className="muted small">
              让 Agent 扮演来访者自动接话，用来验证风险逐级升级与人工审核中断。
              产出会写进当前会话，请勿与真实用户数据混用。
            </p>
            <div className="kv">
              <span>风格</span>
              <select value={simCfg.style} disabled={simBusy}
                onChange={(e) => setSimCfg({ ...simCfg, style: e.target.value })}>
                {sim.styles.map((s) => (
                  <option key={s.key} value={s.key}>{s.name}</option>
                ))}
              </select>
            </div>
            <div className="kv">
              <span>严重程度</span>
              <select value={simCfg.severity} disabled={simBusy}
                onChange={(e) => setSimCfg({ ...simCfg, severity: e.target.value })}>
                {sim.severities.map((s) => (
                  <option key={s.level} value={s.level}>
                    {s.level} {s.name}（{s.target}）
                  </option>
                ))}
              </select>
            </div>
            <div className="kv">
              <span>轮数</span>
              <input type="number" min="1" max="20" value={simCfg.turns} disabled={simBusy}
                onChange={(e) => setSimCfg({ ...simCfg, turns: e.target.value })} />
            </div>
            <div className="kv">
              <span>挂起后</span>
              <select value={simCfg.auto_review} disabled={simBusy}
                onChange={(e) => setSimCfg({ ...simCfg, auto_review: e.target.value })}>
                <option value="approve">自动放行</option>
                <option value="none">停在挂起点（看中断）</option>
                <option value="override">改写并放行</option>
                <option value="reject">拒绝</option>
              </select>
            </div>
            <div className="row">
              <button className="btn primary" disabled={simBusy} onClick={() => runSim(true)}>
                {simBusy ? '对练中…' : '跑一轮'}
              </button>
              <button className="btn" disabled={simBusy} onClick={() => runSim(false)}>
                跑 {simCfg.turns} 轮
              </button>
            </div>
            {simOut && (
              <div className="sim-out small">
                <div>风险轨迹：{(simOut.risk_track || []).join(' → ') || '—'}</div>
                <div>
                  危机分支：{simOut.crisis_at_turn ? `第 ${simOut.crisis_at_turn} 轮` : '未触发'}
                </div>
                <div>
                  人工审核中断：
                  {simOut.interrupted_at_turn ? `第 ${simOut.interrupted_at_turn} 轮` : '未触发'}
                </div>
                <div className="muted">
                  seed {simOut.profile?.seed} · {simOut.profile?.persona}
                </div>
              </div>
            )}
          </div>
        )}

        {live?.facts && (
          <div className="card">
            <h3>本轮抽取的长期记忆</h3>
            {Object.entries(live.facts).map(([k, v]) =>
              Array.isArray(v) && v.length > 0 ? (
                <div key={k} className="fact-row">
                  <span className="chan-name">
                    {k === 'profile_facts' ? '生活事实' : k === 'triggers' ? '触发源'
                      : k === 'events' ? '事件' : '偏好'}
                  </span>
                  {v.join('、')}
                </div>
              ) : null
            )}
          </div>
        )}
      </aside>
    </div>
  )
}
