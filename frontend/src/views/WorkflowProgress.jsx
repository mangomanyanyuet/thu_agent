const RISK_ORDER = { none: 0, low: 1, moderate: 2, high: 3, imminent: 4 }

export default function WorkflowProgress({ live, protocol, events = [], sessionId }) {
  const stages = protocol?.stages || []
  if (!stages.length) return null

  const decisions = events
    .filter((event) => event.session_id === sessionId &&
      (event.kind === 'protocol.decision' || event.kind === 'cbt.stage'))
    .sort((a, b) => String(a.ts || '').localeCompare(String(b.ts || '')))
  const latest = decisions[decisions.length - 1]
  // Backend transition events are emitted after the response is generated:
  // `from` is the stage just completed and `to` is the next active stage.
  const currentId = latest?.to || latest?.from || ''
  const completed = new Set(decisions.map((event) => event.from).filter(Boolean))
  const paused = Boolean(live && (
    live.interrupted || live.pending_review || live.crisis_mode ||
    RISK_ORDER[live.risk_level] >= RISK_ORDER.moderate
  ))

  return (
    <section className="card workflow-card" aria-label="CBT 会谈阶段进度">
      <div className="workflow-heading">
        <div>
          <h3>CBT 阶段进度</h3>
          <p className="muted">{live?.protocol_name || protocol.name || '当前生效方案'}</p>
        </div>
        <span className={`workflow-state ${paused ? 'paused' : 'running'}`}>
          {paused ? '常规流程已暂停' : currentId ? '常规流程' : '等待阶段轨迹'}
        </span>
      </div>
      {paused && (
        <div className="workflow-alert">
          当前进入安全或人工审核分支，本轮不推进 CBT 阶段。
          {live?.risk_level ? ` 风险等级：${live.risk_level}。` : ''}
        </div>
      )}
      {!currentId && !paused && (
        <p className="workflow-footnote">后端尚未返回阶段转移记录，暂不推断当前阶段。</p>
      )}
      <ol className="workflow-steps">
        {stages.map((stage) => {
          const isCurrent = stage.id === currentId
          const status = paused && isCurrent ? 'paused'
            : isCurrent ? 'active'
              : completed.has(stage.id) ? 'completed' : 'pending'
          const label = ({ active: '进行中', completed: '已完成', pending: '未开始', paused: '已暂停' })[status]
          return (
            <li key={stage.id} className={`workflow-step ${status}`} aria-current={isCurrent ? 'step' : undefined}>
              <span className="workflow-dot" aria-hidden="true" />
              <span className="workflow-step-text">
                <strong>{stage.label || stage.id}</strong>
                <small>{label}</small>
              </span>
              <code>{stage.id}</code>
            </li>
          )
        })}
      </ol>
      {latest?.to && latest.from !== latest.to && (
        <p className="workflow-footnote">后端记录的阶段转移：{latest.from} → {latest.to}{latest.reason ? ` · ${latest.reason}` : ''}</p>
      )}
    </section>
  )
}
