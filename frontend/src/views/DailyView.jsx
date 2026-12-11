import { useEffect, useState } from 'react'
import { api } from '../api.js'

/**
 * 每日记录（只读）。
 *
 * 这里是「用户 + 日期 + 来源」的日级聚合，不是会话列表：
 * 文字对话由记忆写回自动沉淀（source=chat）、「视频语音陪伴」收尾沉淀
 * （source=companion），另有演示种子与主动上报的历史数据。
 * 同一天多次会话会合并成一条，因此与顶栏会话下拉不是一一对应；
 * 每条记录展开后可查看来源会话并跳转到顶栏会话选择器。
 */
const TREND_META = {
  up: { text: '上升', cls: 'trend-up', icon: '↑' },
  flat: { text: '平稳', cls: 'trend-flat', icon: '→' },
  down: { text: '下降', cls: 'trend-down', icon: '↓' },
}

const SOURCE_META = {
  chat: { text: '对话自动沉淀', cls: 'ok' },
  companion: { text: '陪伴会话', cls: '' },
  legacy: { text: '演示 / 上报数据', cls: 'subtle' },
}

const sourceOf = (na) => {
  if (na?.source === 'chat') return SOURCE_META.chat
  if (na?.source === 'companion') return SOURCE_META.companion
  return SOURCE_META.legacy
}

const EMOJI = {
  平静: '😌', 愉悦: '🙂', 焦虑: '😰', 低落: '😢',
  烦躁: '😠', 疲惫: '🥱', 紧张: '😬', 惊讶: '😮',
}

export default function DailyView({ userId, overview, onPickSession }) {
  const [records, setRecords] = useState([])
  const [err, setErr] = useState('')
  const [loading, setLoading] = useState(true)
  const [expanded, setExpanded] = useState(null)

  const load = async () => {
    try {
      const rows = await api.daily(userId, 30)
      // 新的在前
      setRecords([...rows].reverse())
      setErr('')
    } catch (e) {
      setErr(String(e.message || e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    setLoading(true)
    load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userId])

  const trend = overview?.risk_trend
  const tm = TREND_META[trend?.trend] || TREND_META.flat

  return (
    <div className="stack">
      <div className="card">
        <h3>每日记录</h3>
        <p className="muted">
          每日记录按「用户 + 日期 + 来源」聚合：文字对话经记忆写回自动沉淀，
          「视频语音陪伴」结束时沉淀，另有演示种子与主动上报的历史数据。
          同一天多次会话会合并，所以这里与顶栏的会话下拉不是一一对应；
          展开记录可查看来源会话，点击会话可跳转查看。
        </p>
        <button className="btn ghost" onClick={load}>刷新</button>
      </div>

      {/* ---------- 风险趋势 ---------- */}
      {trend && trend.days > 0 && (
        <div className="card">
          <h3>风险趋势</h3>
          <div className="trend-head">
            <span>近 {trend.days} 天</span>
            <span className={`trend-tag ${tm.cls}`}>{tm.icon} {tm.text}</span>
          </div>
          <div className="trend-series">
            {(trend.series || []).slice(-14).map((s) => (
              <span
                key={s.date}
                className={`trend-dot lvl-${s.level_num}`}
                title={`${s.date} · ${s.level}`}
              />
            ))}
          </div>
          <div className="daily-metrics">
            <span>当前 <b>{trend.latest}</b></span>
            <span>区间峰值 {trend.peak}</span>
            {trend.high_days > 0 && <span>high 及以上 {trend.high_days} 天</span>}
          </div>
          {trend.consecutive_high_days >= 2 && (
            <p className="trend-warn">
              ⚠ 已连续 {trend.consecutive_high_days} 天处于 high 及以上，建议转人工复核
            </p>
          )}
          <p className="muted small">
            趋势比单点数值更有意义：连续上升比某天突然高更需要关注。
          </p>
        </div>
      )}

      {/* ---------- 记录列表 ---------- */}
      <div className="card">
        <h3>历史记录（{records.length}）</h3>
        {err && <div className="voice-err">{err}</div>}
        {loading && <p className="muted">加载中…</p>}
        {!loading && records.length === 0 && (
          <p className="muted">
            暂无记录。完成一轮文字对话或一次「视频语音陪伴」，
            且会谈正常走到记忆写回后即可出现在这里。
          </p>
        )}

        {records.map((r) => {
          const na = r.narrative_analysis || {}
          const sm = sourceOf(na)
          // 兼容旧陪伴记录的单数 session_id；只有 ses_* 在顶栏会话下拉里，
          // 陪伴会话是 cmp_*，不在 session 表，不能作为跳转目标。
          const sids = Array.isArray(na.session_ids)
            ? na.session_ids.filter((x) => typeof x === 'string' && x)
            : (na.session_id ? [na.session_id] : [])
          const chatSids = sids.filter((x) => x.startsWith('ses_'))
          const otherSids = sids.filter((x) => !x.startsWith('ses_'))
          const open = expanded === r.id
          return (
            <div
              key={r.id}
              className={`daily-row ${r.inconsistency ? 'warn' : ''}`}
              onClick={() => setExpanded(open ? null : r.id)}
            >
              <div className="daily-head">
                <b>{r.date}</b>
                <span className={`chip ${sm.cls}`}>{sm.text}</span>
                {na.dominant_emotion && (
                  <span className="chip">
                    {EMOJI[na.dominant_emotion] || ''} {na.dominant_emotion}
                  </span>
                )}
                {na.risk_level && na.risk_level !== 'none' && (
                  <span className="chip warn">风险 {na.risk_level}</span>
                )}
                {r.inconsistency && <span className="chip warn">⚠ 模态不一致</span>}
                <span className="muted small">{open ? '收起' : '展开'}</span>
              </div>

              {na.avg_valence != null && (
                <div className="daily-metrics">
                  <span>愉悦度 {na.avg_valence > 0 ? '+' : ''}{na.avg_valence}</span>
                  {na.avg_arousal != null && <span>唤醒度 {na.avg_arousal}</span>}
                  {na.turn_count ? <span>{na.turn_count} 轮</span> : null}
                  {na.duration_sec ? <span>{Math.round(na.duration_sec)}s</span> : null}
                </div>
              )}

              {r.modality_summary && (
                <div className="muted small">{r.modality_summary}</div>
              )}

              {open && (
                <div className="daily-detail">
                  <div className="daily-src">
                    <b>来源会话</b>
                    {sids.length > 0 ? (
                      <span className="muted small">
                        关联 {sids.length} 次会话（日级聚合，多条会话合并为一条记录）
                      </span>
                    ) : (
                      <span className="muted small">
                        {sm === SOURCE_META.legacy
                          ? '历史数据无会话溯源（演示种子或主动上报）'
                          : '该日无剩余关联会话（可能已被擦除）'}
                      </span>
                    )}
                    {(chatSids.length > 0 || otherSids.length > 0) && (
                      <div className="session-links">
                        {chatSids.map((sid) => (
                          <button key={sid} className="btn tiny ghost"
                            title="在顶栏会话下拉中选中，并跳转到对话页查看"
                            onClick={(e) => {
                              e.stopPropagation()
                              onPickSession?.(sid)
                            }}>
                            {sid.slice(0, 12)}… ↗
                          </button>
                        ))}
                        {otherSids.map((sid) => (
                          <span key={sid} className="chip subtle" title="陪伴会话不在顶栏会话下拉中">
                            {sid}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                  {r.narrative && (
                    <div className="daily-narrative">{r.narrative}</div>
                  )}
                  {na.themes?.length > 0 && (
                    <div className="daily-metrics">
                      <span>主题：{na.themes.join('、')}</span>
                    </div>
                  )}
                  {na.risk_evidence?.length > 0 && (
                    <div className="daily-evidence">
                      <b>风险证据：</b>
                      {na.risk_evidence.map((e, i) => <div key={i}>· {e}</div>)}
                    </div>
                  )}
                  {r.audio_features && Object.keys(r.audio_features).length > 0 && (
                    <pre className="daily-json">
                      {JSON.stringify(r.audio_features, null, 2)}
                    </pre>
                  )}
                </div>
              )}
            </div>
          )
        })}
      </div>
    </div>
  )
}
