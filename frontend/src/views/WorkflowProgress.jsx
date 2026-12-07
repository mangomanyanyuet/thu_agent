const RISK_ORDER = { none: 0, low: 1, moderate: 2, high: 3, imminent: 4 }

function stagesFor(isFy, protocol, fyStatus) {
  if (isFy) {
    const labels = fyStatus?.config?.node_labels || {}
    return Object.keys(labels).sort().map((id) => ({ id, label: labels[id] || id }))
  }
  return (protocol?.stages || []).map((stage) => ({
    id: stage.id,
    label: stage.label || stage.id,
  }))
}

export default function WorkflowProgress({
  live, protocol, fyStatus, events = [], sessionId, school,
  onSchoolChange, switching = false, error = '',
}) {
  const isFy = school === 'fy'
  const stages = stagesFor(isFy, protocol, fyStatus)

  // 同一会话可反复切换流派；按最近一次 school.switch 截断，避免旧轨迹串台。
  const switchEvents = events
    .filter((event) => event.session_id === sessionId && event.kind === 'school.switch')
    .sort((a, b) => String(a.ts || '').localeCompare(String(b.ts || '')))
  const switchTs = switchEvents[switchEvents.length - 1]?.ts || ''

  const decisions = events
    .filter((event) => {
      if (event.session_id !== sessionId) return false
      if (String(event.ts || '') < switchTs) return false
      if (isFy) return event.kind === 'fy.node' && event.school === 'fy'
      return (event.kind === 'protocol.decision' || event.kind === 'cbt.stage') &&
        event.school !== 'fy'
    })
    .sort((a, b) => String(a.ts || '').localeCompare(String(b.ts || '')) ||
      ((Number(a.turn) || 0) - (Number(b.turn) || 0)))
  const latest = decisions[decisions.length - 1]

  // 后端事件在回复生成过程中写入；meta 可让第一帧就显示正确节点/阶段。
  const currentId = latest?.to || latest?.from ||
    (isFy ? live?.fy_node : live?.cbt_stage) || ''
  const completed = new Set(decisions.map((event) => event.from).filter(Boolean))
  const riskPaused = Boolean(live && (
    live.interrupted || live.pending_review || live.crisis_mode ||
    RISK_ORDER[live.risk_level] >= RISK_ORDER.moderate
  ))
  // FY 安全分支不经过 fy_router，也不会写 fy.node；此时 meta.fy_node 为空。
  const safetyPaused = isFy && Boolean(live && live.school === 'fy' && !live.fy_node)
  const paused = riskPaused || safetyPaused
  const flowName = isFy ? 'FY 节点进度' : 'CBT 阶段进度'
  const flowUnit = isFy ? 'FY 节点' : 'CBT 阶段'

  return (
    <section className="card workflow-card" aria-label={`${flowName}与流派切换`}>
      <div className="workflow-heading">
        <div>
          <h3>{flowName}</h3>
          <p className="muted">
            {isFy
              ? (live?.protocol_name || fyStatus?.config?.id || 'FY 节点配置')
              : (live?.protocol_name || protocol?.name || '当前生效方案')}
          </p>
        </div>
        <span className={`workflow-state ${paused ? 'paused' : 'running'}`}>
          {paused ? '常规流程已暂停' : currentId ? '常规流程' : '等待阶段轨迹'}
        </span>
      </div>

      <div className="school-switch" role="group" aria-label="会谈流派切换">
        <button type="button" className={isFy ? '' : 'active'} aria-pressed={!isFy}
          disabled={switching || !onSchoolChange} onClick={() => onSchoolChange?.('cbt')}>
          CBT 阶段
        </button>
        <button type="button" className={isFy ? 'active' : ''} aria-pressed={isFy}
          disabled={switching || !onSchoolChange} onClick={() => onSchoolChange?.('fy')}>
          FY 节点
        </button>
      </div>

      {error && <div className="workflow-alert">{error}</div>}
      {isFy && fyStatus?.config && !fyStatus.config.valid && (
        <div className="workflow-alert">
          FY 节点配置校验未通过：{(fyStatus.config.errors || []).join('；') || '请检查 backend/fy 配置'}
        </div>
      )}
      {paused && (
        <div className="workflow-alert">
          当前进入安全或人工审核分支，本轮不推进{flowUnit}。
          {live?.risk_level && live.risk_level !== 'none' ? ` 风险等级：${live.risk_level}。` : ''}
        </div>
      )}
      {!stages.length && (
        <p className="workflow-footnote">
          {isFy ? 'FY 节点配置读取中…' : '会谈方案读取中…'}
        </p>
      )}
      {!currentId && !paused && stages.length > 0 && (
        <p className="workflow-footnote">后端尚未返回阶段转移记录，暂不推断当前{flowUnit}。</p>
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
        <p className="workflow-footnote">
          后端记录的{isFy ? '节点' : '阶段'}转移：{latest.from || '入口'} → {latest.to}
          {latest.reason ? ` · ${latest.reason}` : ''}
          {isFy && latest.next_hint && latest.next_hint !== latest.to
            ? ` · 建议下一节点 ${latest.next_hint}` : ''}
        </p>
      )}
    </section>
  )
}
