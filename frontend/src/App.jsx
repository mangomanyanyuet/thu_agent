import { useCallback, useEffect, useRef, useState } from 'react'
import { api, session } from './api.js'
import LoginView from './views/LoginView.jsx'
import CompanionView from './views/CompanionView.jsx'
import ChatView from './views/ChatView.jsx'
import DailyView from './views/DailyView.jsx'
import ScaleView from './views/ScaleView.jsx'
import ProfileView from './views/ProfileView.jsx'
import ReviewView from './views/ReviewView.jsx'
import TuningView from './views/TuningView.jsx'
import TraceView from './views/TraceView.jsx'
import EventTraceView from './views/EventTraceView.jsx'
import HomeView from './views/HomeView.jsx'
import DiaryView from './views/DiaryView.jsx'
import { RISK_META } from './theme.js'
import { mediaDiagnosis } from './env.js'

// 单一入口：所有能力平铺在同一导航下，不再区分版本。
const SECTIONS = [
  { key: 'home', label: '首页', comp: HomeView },
  { key: 'chat', label: '对话', comp: ChatView },
  { key: 'companion', label: '视频语音陪伴', comp: CompanionView },
  { key: 'diary', label: '我的日记', comp: DiaryView },
  { key: 'daily', label: '每日记录', comp: DailyView },
  { key: 'scale', label: '量表', comp: ScaleView },
  { key: 'profile', label: '画像与趋势', comp: ProfileView },
  { key: 'review', label: '人工审核台', comp: ReviewView },
  { key: 'tuning', label: '临床参数', comp: TuningView },
  { key: 'trace', label: '上下文装配', comp: TraceView },
  { key: 'events', label: '决策轨迹', comp: EventTraceView },
]

export default function App() {
  const [auth, setAuth] = useState(() => session.get())
  const [section, setSection] = useState('home')
  const [chatSeed, setChatSeed] = useState(null) // 从首页带进文字对话的首句 {text, key}
  const [sessionId, setSessionId] = useState(localStorage.getItem('mt_sid') || '')
  const [overview, setOverview] = useState(null)
  const [health, setHealth] = useState(null)
  const [sessions, setSessions] = useState([])
  const [liveRisk, setLiveRisk] = useState('')
  const [error, setError] = useState('')
  const [eraseBusy, setEraseBusy] = useState(false)
  const [eraseConfirm, setEraseConfirm] = useState(false)
  const [eraseMsg, setEraseMsg] = useState('')
  const [mediaDiag] = useState(() => mediaDiagnosis())
  const creatingRef = useRef(null)
  const seedKeyRef = useRef(0)

  const userId = auth.user_id || ''

  const httpsHint = !mediaDiag.ok ? `https://${window.location.hostname}:8443` : ''

  useEffect(() => {
    if (sessionId) localStorage.setItem('mt_sid', sessionId)
    setLiveRisk('')
  }, [sessionId])

  useEffect(() => {
    const onUnauth = () => setAuth({ token: '', user_id: '', username: '' })
    const onGotoTuning = () => { setSection('tuning') }
    window.addEventListener('mt:unauthorized', onUnauth)
    window.addEventListener('mt:goto-tuning', onGotoTuning)
    return () => {
      window.removeEventListener('mt:unauthorized', onUnauth)
      window.removeEventListener('mt:goto-tuning', onGotoTuning)
    }
  }, [])

  const refreshOverview = useCallback(async () => {
    if (!userId) return
    try {
      const [ov, h, sl] = await Promise.all([
        api.overview(userId),
        api.health(),
        api.listSessions(userId).catch(() => []),
      ])
      setOverview(ov); setHealth(h); setSessions(sl || []); setError('')
    } catch (e) { setError(String(e.message || e)) }
  }, [userId])

  useEffect(() => { refreshOverview() }, [refreshOverview])

  const ensureSession = useCallback(async (school) => {
    if (sessionId) return sessionId
    if (creatingRef.current) return creatingRef.current
    creatingRef.current = (async () => {
      try {
        // 显式传入优先；否则沿用用户在聊天页选过的流派（仅影响新建会话）。
        let preferred = school
        if (!preferred) {
          try { preferred = localStorage.getItem('mt_school') || undefined } catch { preferred = undefined }
        }
        const { session_id: sid } = await api.createSession(userId, preferred)
        setSessionId(sid); refreshOverview(); return sid
      } finally { creatingRef.current = null }
    })()
    return creatingRef.current
  }, [sessionId, userId, refreshOverview])

  // 会话选择器：切换历史会话，或擦除后清空当前会话。
  // 必须显式清 mt_sid —— 原 useEffect 只在 sessionId 非空时写入，
  // 不清会让 ensureSession() 继续返回已删的 sid，导致 /api/chat 404。
  const selectSession = useCallback((sid) => {
    setSessionId(sid)
    if (sid) localStorage.setItem('mt_sid', sid)
    else localStorage.removeItem('mt_sid')
    setLiveRisk('')
    setEraseConfirm(false)
    setEraseMsg('')
  }, [])

  const doErase = async () => {
    if (!sessionId || eraseBusy) return
    const target = sessionId
    setEraseBusy(true); setEraseMsg('')
    try {
      const out = await api.eraseSession(userId, target, 'UI 擦除当前会话')
      setEraseMsg(`已擦除会话 ${target.slice(0, 12)}…（${out.level}，节点状态已重置）`)
      selectSession('')
      await refreshOverview()
    } catch (e) {
      setEraseMsg(`擦除失败：${String(e.message || e)}`)
    } finally {
      setEraseBusy(false); setEraseConfirm(false)
    }
  }

  const handleLogout = async () => {
    try { await api.logout() } catch { /* ignore */ }
    session.clear(); localStorage.removeItem('mt_sid')
    setSessionId(''); setOverview(null); setSessions([]); setLiveRisk('')
    setAuth({ token: '', user_id: '', username: '' })
    setSection('home')
  }

  // 首页首句直达文字对话：只切导航，发送与流式回复由 ChatView 负责
  const startChat = useCallback((seed) => {
    setChatSeed(seed?.text ? { ...seed, key: ++seedKeyRef.current } : null)
    setSection('chat')
  }, [])

  if (!auth.token || !auth.user_id) {
    return <LoginView onAuthed={setAuth} />
  }

  const currentSession = (sessions || []).find((s) => s.id === sessionId)
  // 未沉淀且被风险审核挂起 / 标记为中断：给出可操作的放行提示，
  // 而不是让用户以为「每日记录漏了」。
  const currentPending = !!currentSession && !currentSession.has_daily &&
    (currentSession.interrupted || currentSession.pending_review)
  const latestRisk = liveRisk || currentSession?.last_risk || 'none'
  const risk = RISK_META[latestRisk] || RISK_META.none

  const childProps = {
    userId, sessionId, ensureSession, overview, sessions,
    refresh: refreshOverview, onRisk: setLiveRisk,
  }

  const accountBar = () => (
    <div className="topbar">
      <div className="brand" onClick={() => setSection('home')} style={{ cursor: 'pointer' }}>
        <span className="logo">MT</span>
        <div><h1>MindTrace</h1><p>你的情绪陪伴助手</p></div>
      </div>
      <div className="controls">
        <div className="who">
          <span className="who-avatar">{(auth.username || '?')[0].toUpperCase()}</span>
          <div className="who-text"><b>{auth.username}</b></div>
        </div>
        <span className="badge" style={{ color: risk.color, background: risk.bg }}>
          当前风险：{risk.label}
        </span>
        {health && <span className="badge subtle">LLM: {health.llm_provider}</span>}
        {sessions.length > 0 && (
          <select className="session-pick" aria-label="选择会话"
            value={sessionId || ''} onChange={(e) => selectSession(e.target.value)}>
            <option value="">（选择历史会话）</option>
            {sessions.map((s) => (
              <option key={s.id} value={s.id}>
                {(s.started_at || '').slice(5, 16)} · {s.id.slice(0, 12)} · {s.school}
                · {s.has_daily ? '已沉淀' : '未沉淀'}
              </option>
            ))}
          </select>
        )}
        {currentPending && (
          <span className="settle-hint">
            该会话未沉淀每日记录：可能被风险审核挂起，
            <button className="link-btn" onClick={() => setSection('review')}>
              去人工审核台放行
            </button>后刷新
          </span>
        )}
        {!eraseConfirm ? (
          <button className="btn ghost danger" disabled={!sessionId || eraseBusy}
            onClick={() => setEraseConfirm(true)}>擦除当前会话</button>
        ) : (
          <>
            <span className="erase-warn">
              将抹除该会话的全部记录，并清空本用户长期画像、重算当日记录
            </span>
            <button className="btn danger" disabled={eraseBusy} onClick={doErase}>
              {eraseBusy ? '擦除中…' : '确认擦除'}
            </button>
            <button className="btn ghost" onClick={() => setEraseConfirm(false)}>取消</button>
          </>
        )}
        {eraseMsg && <span className="erase-msg">{eraseMsg}</span>}
        <button className="btn ghost" onClick={handleLogout}>登出</button>
      </div>
    </div>
  )

  // 语音/视频提示只对陪伴页有意义
  const mediaNotice = !mediaDiag.ok && (
    <div className="media-notice">
      <b>⚠ 语音与视频不可用</b>：{mediaDiag.reason}。
      {httpsHint && (
        <> 请用 HTTPS 打开：<a href={httpsHint} target="_blank" rel="noreferrer">{httpsHint}</a>
          （证书自签，提示"不安全"时选"继续访问"）；纯文字对话不受影响。</>
      )}
      {!httpsHint && <> {mediaDiag.fix}</>}
    </div>
  )

  // 以下视图需要额外 props；childProps 是各组件 props 的超集，多余项被 React 忽略。
  const extra = {
    home: {
      onNavigate: (t) => (t === 'chat' ? startChat() : setSection(t)),
      onStartChat: startChat,
    },
    chat: { initial: chatSeed },
    diary: { onBack: () => setSection('home') },
    // 每日记录展开来源会话后跳转：选中顶栏会话并切到对话页
    daily: { onPickSession: (sid) => { selectSession(sid); setSection('chat') } },
  }
  const Active = SECTIONS.find((s) => s.key === section)?.comp || HomeView

  return (
    <div className="app">
      {accountBar()}

      {section === 'companion' && mediaNotice}

      <nav className="tabs">
        {SECTIONS.map((s) => (
          <button key={s.key}
            className={section === s.key ? 'tab active' : 'tab'}
            onClick={() => setSection(s.key)}>
            {s.label}
            {s.key === 'review' && overview?.risk_flags?.filter(
              (f) => !f.handled && ['moderate', 'high', 'imminent'].includes(f.level)).length > 0 && (
              <span className="dot" />
            )}
          </button>
        ))}
      </nav>

      <main className="content">
        <Active {...childProps} {...(extra[section] || {})} />
      </main>

      <footer className="footnote">
        本系统为技术演示骨架，不提供医疗诊断。紧急情况请拨打
        {overview?.hotlines?.map((h) => ` ${h.name} ${h.number}`).join(' / ') || ' 12356'}。
      </footer>
    </div>
  )
}
