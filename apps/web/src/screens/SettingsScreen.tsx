import React from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { listAudit, type AuditEntry } from '../api/audit'
import { debugLogLineLabel, getDebugLogs, reapOrphanedJobs, type DebugLogs } from '../api/debug'
import { cancelRun } from '../api/runs'
import { changePassword } from '../api/auth'
import { ApiError } from '../api/client'
import { getPlatformSupport, type PlatformSupport } from '../api/platformSupport'
import {
  getCollaborationSettings,
  getImageGenSettings,
  getVideoGenSettings,
  saveCollaborationSettings,
  saveImageGenSettings,
  saveVideoGenSettings,
  testImageGenSettings,
  testVideoGenSettings,
  type ImageGenSettings,
  type MediaGenSettings,
  type VideoGenSettings,
  type MediaGenSettingsUpdate,
  type MediaGenTestResult,
  getPermissionSettings,
  savePermissionSettings,
  getRunSettings,
  saveRunSettings,
  type RunSettings,
  getSatpamSettings,
  saveSatpamSettings,
  type SatpamSettings,
  getRecommendedTools,
  getSkillRoots,
  saveSkillRoots,
  type RecommendedTool,
} from '../api/settings'
import type { UpdateStatus } from '../api/updates'
import remoteAccessGuide from '../content/remote-access-guide.md?raw'
import type { Profile, Project, Runner, User } from '../types'
import { getMasterSettings, saveMasterSettings, type MasterSettings } from '../api/master'
import type { RunnerReadinessMap } from '../components/shell/runnerReadiness'
import { LOCAL_CORE_TOUR_DONE } from '../components/shell/CoreTour'
import { RunnersScreen } from './RunnersScreen'
import { WikiScreen } from './WikiScreen'
import { ProjectsScreen } from './ProjectsScreen'

export function CollaborationSettingsPanel({ token }: { token: string }) {
  const [brainstormAgents, setBrainstormAgents] = React.useState<2 | 3>(3)
  const [debateRounds, setDebateRounds] = React.useState<2 | 3 | 4>(2)
  const [busy, setBusy] = React.useState(false)
  const [loaded, setLoaded] = React.useState(false)
  const [error, setError] = React.useState('')
  React.useEffect(() => {
    let alive = true
    getCollaborationSettings(token).then(r => {
      if (alive) { setBrainstormAgents(r.brainstorm_agents); setDebateRounds(r.debate_rounds); setLoaded(true) }
    }).catch(err => { if (alive) setError(`Could not load collaboration settings: ${err instanceof Error ? err.message : String(err)}`) })
    return () => { alive = false }
  }, [token])
  const save = async (nextBrainstorm = brainstormAgents, nextDebate = debateRounds) => {
    setBusy(true); setError('')
    try {
      const r = await saveCollaborationSettings(token, { brainstorm_agents: nextBrainstorm, debate_rounds: nextDebate })
      setBrainstormAgents(r.brainstorm_agents); setDebateRounds(r.debate_rounds)
    } catch (err) { setError(String(err)) } finally { setBusy(false) }
  }
  return <div className="panel"><div className="panel-head"><h3>Collaboration defaults</h3><span>Brainstorm &amp; Debate</span></div>
    <p className="muted">Defaults for multi-agent prompt modes. Brainstorm runs agents in parallel; Debate alternates two agents across rounds before synthesis.</p>
    <div className="settings-rows">
      <span className="srow-label">Brainstorm agents</span>
      <div className="seg sm">{([2, 3] as const).map(n => <button key={n} type="button" className={brainstormAgents === n ? 'active' : ''} disabled={busy || !loaded} onClick={() => { setBrainstormAgents(n); void save(n, debateRounds) }}>{n}</button>)}</div>
      <span className="srow-label">Debate rounds</span>
      <div className="seg sm">{([2, 3, 4] as const).map(n => <button key={n} type="button" className={debateRounds === n ? 'active' : ''} disabled={busy || !loaded} onClick={() => { setDebateRounds(n); void save(brainstormAgents, n) }}>{n}</button>)}</div>
    </div>
    {error && <p className="error-text">{error}</p>}
  </div>
}

/** Round steps (seconds) used to build preset pickers within a range. */
const PRESET_NICE_STEPS = [15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200]

/**
 * Preset picker values derived from the backend's min/max: round steps inside
 * the range (evenly sampled when there are many), always including the current
 * value even when it sits off the grid.
 */
export function settingsPresets(min: number, max: number, current: number, count = 5): number[] {
  const lo = Math.min(min, max)
  const hi = Math.max(min, max)
  const nice = PRESET_NICE_STEPS.filter(v => v >= lo && v <= hi)
  let grid: number[]
  if (nice.length > count) {
    grid = Array.from({ length: count }, (_, i) => nice[Math.round((i * (nice.length - 1)) / (count - 1))])
  } else if (nice.length >= 2) {
    grid = nice
  } else {
    grid = Array.from({ length: count }, (_, i) => Math.round(lo + ((hi - lo) * i) / (count - 1)))
  }
  return [...new Set([...grid, current])].sort((a, b) => a - b)
}

/** Short label for a preset picker value in seconds. */
export function settingsPresetLabel(s: number): string {
  if (s % 3600 === 0) return `${s / 3600}h`
  if (s % 60 === 0) return `${s / 60}m`
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m${s % 60}s`
}

export function TurnQuotaPanel({ token }: { token: string }) {
  const [settings, setSettings] = React.useState<RunSettings | null>(null)
  const [seconds, setSeconds] = React.useState(900)
  const [busy, setBusy] = React.useState(false)
  const [error, setError] = React.useState('')
  React.useEffect(() => {
    let alive = true
    getRunSettings(token).then(r => {
      if (alive) { setSettings(r); setSeconds(r.run_timeout_seconds) }
    }).catch(err => { if (alive) setError(`Could not load turn quota: ${err instanceof Error ? err.message : String(err)}`) })
    return () => { alive = false }
  }, [token])
  const save = async (nextSeconds: number) => {
    setBusy(true); setError('')
    try {
      const r = await saveRunSettings(token, nextSeconds)
      setSeconds(r.run_timeout_seconds)
    } catch (err) { setError(String(err)) } finally { setBusy(false) }
  }
  const continuationLimit = settings?.continuation_limit ?? 0
  const presets = settings ? settingsPresets(settings.min_seconds, settings.max_seconds, seconds) : []
  return <div className="panel"><div className="panel-head"><h3>Turn quota</h3><span>{settings ? `${Math.round(seconds / 60)} min per turn` : 'loading'}</span></div>
    <p className="muted">How long one agent turn may run before it is cut off. A job turn that hits the quota automatically continues from where it stopped (same session and files), up to {continuationLimit} times - then the job stops for your review.</p>
    <p className="muted">The continuation limit is fixed at startup via the <code>PROXIMA_RUN_CONTINUATION_LIMIT</code> environment variable.</p>
    <div className="settings-rows">
      <span className="srow-label">Per-turn limit</span>
      <div className="seg sm">{presets.map(s => <button key={s} type="button" className={seconds === s ? 'active' : ''} disabled={busy || !settings} onClick={() => { setSeconds(s); void save(s) }}>{settingsPresetLabel(s)}</button>)}</div>
    </div>
    {error && <p className="error-text">{error}</p>}
  </div>
}

export function SatpamPanel({ token }: { token: string }) {
  const [settings, setSettings] = React.useState<SatpamSettings | null>(null)
  const [stallTurns, setStallTurns] = React.useState(2)
  const [checkSeconds, setCheckSeconds] = React.useState(60)
  const [busy, setBusy] = React.useState(false)
  const [error, setError] = React.useState('')
  React.useEffect(() => {
    let alive = true
    getSatpamSettings(token).then(r => {
      if (alive) { setSettings(r); setStallTurns(r.stall_turns); setCheckSeconds(r.check_seconds) }
    }).catch(err => { if (alive) setError(`Could not load watchdog settings: ${err instanceof Error ? err.message : String(err)}`) })
    return () => { alive = false }
  }, [token])
  const save = async (nextTurns: number, nextSeconds: number) => {
    setBusy(true); setError('')
    try {
      const r = await saveSatpamSettings(token, { stall_turns: nextTurns, check_seconds: nextSeconds })
      setStallTurns(r.stall_turns); setCheckSeconds(r.check_seconds)
    } catch (err) { setError(String(err)) } finally { setBusy(false) }
  }
  const turnPresets = settings ? settingsPresets(settings.min_stall_turns, settings.max_stall_turns, stallTurns) : []
  const cadencePresets = settings ? settingsPresets(settings.min_check_seconds, settings.max_check_seconds, checkSeconds) : []
  return <div className="panel"><div className="panel-head"><h3>Watchdog</h3><span>satpam</span></div>
    <p className="muted">A background watchdog checks every running job's continuation turns for real progress (repo changes, non-repeating output). A stuck job gets one corrective nudge, then a clean restart — automatic only for non-repo work; restarting a repo job always asks you first. Every action shows in the task's log.</p>
    <div className="settings-rows">
      <span className="srow-label">Act after</span>
      <div className="seg sm">{turnPresets.map(n => <button key={n} type="button" className={stallTurns === n ? 'active' : ''} disabled={busy || !settings} onClick={() => { setStallTurns(n); void save(n, checkSeconds) }}>{n} turn{n > 1 ? 's' : ''}</button>)}</div>
    </div>
    <div className="settings-rows">
      <span className="srow-label">Check every</span>
      <div className="seg sm">{cadencePresets.map(s => <button key={s} type="button" className={checkSeconds === s ? 'active' : ''} disabled={busy || !settings} onClick={() => { setCheckSeconds(s); void save(stallTurns, s) }}>{settingsPresetLabel(s)}</button>)}</div>
    </div>
    {error && <p className="error-text">{error}</p>}
  </div>
}

function RecommendedToolsPanel({ token }: { token: string }) {
  const [tools, setTools] = React.useState<RecommendedTool[]>([])
  const [error, setError] = React.useState('')
  React.useEffect(() => {
    let alive = true
    getRecommendedTools(token).then(r => { if (alive) setTools(r.tools) }).catch(err => { if (alive) setError(`Could not load recommended tools: ${err instanceof Error ? err.message : String(err)}`) })
    return () => { alive = false }
  }, [token])
  if (error) return <div className="panel"><div className="panel-head"><h3>Recommended tools</h3><span>PATH probe</span></div><p className="error-text">{error}</p></div>
  if (!tools.length) return null
  const present = tools.filter(t => t.present).length
  return <div className="panel">
    <div className="panel-head"><h3>Recommended tools</h3><span>{present}/{tools.length} on PATH</span></div>
    <p className="muted">Host CLIs Proxima advertises to agents when found on PATH. Bring your own - nothing is installed for you, and a missing tool never blocks a run. Optional tools like <code>headroom</code> / <code>headroom-ai</code> are best-practice for host-side token savings; if you install a headroom MCP server, enable it under a profile&apos;s Skills &amp; MCP panel (no wrap-by-default).</p>
    <div className="tools-list">
      {tools.map(t => <div className="tools-row" key={t.bin}>
        <code>{t.detectedBin || t.bin}</code>
        <span className="tools-use">{t.use}</span>
        <span className={`tools-status ${t.present ? 'present' : ''}`}>{t.present ? 'available' : t.install ? `not found · ${t.install}` : 'not found'}</span>
      </div>)}
    </div>
  </div>
}

function CustomSkillRootsPanel({ token }: { token: string }) {
  const [roots, setRoots] = React.useState<string[] | null>(null)
  const [draft, setDraft] = React.useState('')
  const [busy, setBusy] = React.useState(false)
  const [error, setError] = React.useState('')
  React.useEffect(() => {
    let alive = true
    getSkillRoots(token).then(r => { if (alive) setRoots(r.roots) }).catch(err => { if (alive) setError(`Could not load skill roots: ${err instanceof Error ? err.message : String(err)}`) })
    return () => { alive = false }
  }, [token])
  const save = async (next: string[]) => {
    setBusy(true); setError('')
    try {
      const r = await saveSkillRoots(token, next)
      setRoots(r.roots)
    } catch (e: any) {
      setError(String(e?.message || e))
    } finally {
      setBusy(false)
    }
  }
  const add = () => {
    const path = draft.trim()
    if (!path || !roots || roots.includes(path)) return
    setDraft('')
    void save([...roots, path])
  }
  const remove = (path: string) => void save((roots || []).filter(r => r !== path))
  return <div className="panel">
    <div className="panel-head"><h3>Custom skill roots</h3><span>{roots ? `${roots.length} path${roots.length === 1 ? '' : 's'}` : 'loading'}</span></div>
    <p className="muted">Extra absolute directories included in every runner&apos;s skill scan (global, not per-profile). Invalid paths are skipped with a warning on rescan — they never crash detection. Enabled skills become <code>/skill-name</code> commands in Chat.</p>
    <ul className="tools-list">
      {(roots || []).map(path => <li className="tools-row" key={path}>
        <code>{path}</code>
        <button type="button" className="link-button" disabled={busy || !roots} onClick={() => remove(path)}>Remove</button>
      </li>)}
      {roots && !roots.length && <li className="muted">No custom roots yet.</li>}
    </ul>
    <div className="settings-rows">
      <input className="profile-caps-filter" value={draft} onChange={e => setDraft(e.target.value)} placeholder="/absolute/path/to/skills" disabled={busy || !roots} onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); add() } }} />
      <button type="button" className="ghost-button sm" disabled={busy || !roots || !draft.trim()} onClick={add}>Add path</button>
    </div>
    {error && <p className="error-text">{error}</p>}
  </div>
}

export function PermissionsPanel({ token }: { token: string }) {
  const [on, setOn] = React.useState(false)
  const [loaded, setLoaded] = React.useState(false)
  const [busy, setBusy] = React.useState(false)
  const [error, setError] = React.useState('')
  React.useEffect(() => {
    let alive = true
    getPermissionSettings(token).then(r => { if (alive) { setOn(r.auto_approve); setLoaded(true) } }).catch(err => { if (alive) setError(`Could not load permission settings: ${err instanceof Error ? err.message : String(err)}`) })
    return () => { alive = false }
  }, [token])
  const toggle = async () => {
    setBusy(true); setError('')
    try { const r = await savePermissionSettings(token, !on); setOn(r.auto_approve) } catch (err) { setError(`Could not save: ${err instanceof Error ? err.message : String(err)}`) } finally { setBusy(false) }
  }
  return <div className="panel"><div className="panel-head"><h3>Agent permissions</h3><span>{on ? 'auto-approve' : 'ask each time'}</span></div>
    <p className="muted">When on, agents run tools (commands, file edits) without asking - no approval cards. Off = you approve each sensitive action. Faster, but removes the safety prompt.</p>
    <button type="button" className={`toggle-pill ${on ? 'on' : ''}`} onClick={() => void toggle()} disabled={busy || !loaded} aria-pressed={on} aria-label={on ? 'Auto-approve on' : 'Ask each time'}><span className="toggle-knob" aria-hidden="true" />{busy ? '…' : on ? 'Auto-approve on' : 'Ask each time'}</button>
    {error && <p className="error-text">{error}</p>}
  </div>
}
import { THEMES, FONTS, FONT_SIZE_MIN, FONT_SIZE_MAX, getTheme, getFont, getFontSize, applyTheme, applyFont, applyFontSize, type ThemeKey, type FontKey } from '../theme'
import { notifySupported, notifyEnabled, notifyBlocked, notifyEnableFailureHint, enableNotifications, setNotifyPref } from '../lib/notify'
import { getGoalMaxIter, setGoalMaxIter } from '../lib/goal'
import { Dropdown } from '../components/ui/Dropdown'

const fmtTime = (s: string) => { try { return new Date(s.replace(' ', 'T') + (s.endsWith('Z') ? '' : 'Z')).toLocaleString() } catch { return s } }
const auditTone = (a: string) => /error|delete|remove|revoke/.test(a) ? 'danger' : /login|redeem|create|invite|provision/.test(a) ? 'accent' : ''
const shortText = (s?: string | null, max = 120) => {
  const clean = (s || '').replace(/\s+/g, ' ').trim()
  return clean.length > max ? `${clean.slice(0, max - 1)}…` : clean
}

/** Pretty-print audit metadata JSON for the owner-facing log (not raw dumps). */
export function formatAuditMeta(raw: string | null | undefined, max = 160): string {
  const text = (raw || '').trim()
  if (!text || text === '{}') return ''
  let value: unknown = text
  try { value = JSON.parse(text) } catch { return shortText(text, max) }
  // Historical bug: settings audits stored json.dumps(obj) inside {"path": "..."}.
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const obj = value as Record<string, unknown>
    const keys = Object.keys(obj)
    if (keys.length === 1 && keys[0] === 'path' && typeof obj.path === 'string') {
      const pathVal = obj.path.trim()
      if ((pathVal.startsWith('{') && pathVal.endsWith('}')) || (pathVal.startsWith('[') && pathVal.endsWith(']'))) {
        try { value = JSON.parse(pathVal) } catch { return shortText(pathVal, max) }
      } else {
        return shortText(pathVal, max)
      }
    }
  }
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    const parts = Object.entries(value as Record<string, unknown>)
      .filter(([, v]) => v !== null && v !== undefined && v !== '')
      .map(([k, v]) => `${k}: ${typeof v === 'string' ? v : JSON.stringify(v)}`)
    return shortText(parts.join(' · ') || text, max)
  }
  if (typeof value === 'string') return shortText(value, max)
  return shortText(JSON.stringify(value), max)
}
export type SettingsSectionKey = 'account' | 'projects' | 'master' | 'agents' | 'knowledge' | 'media' | 'remote' | 'help' | 'diagnostics'

/**
 * Flat section metadata. Menu order is SETTINGS_GROUPS.
 * Nav rows are title-only; `hint` is the panel blurb and the menu tooltip / aria detail.
 * Keep `SettingsSectionKey` stable — deep links and tests key on it, not on labels.
 */
export const SETTINGS_SECTIONS: { key: SettingsSectionKey; label: string; hint: string }[] = [
  { key: 'projects', label: 'Projects', hint: 'Link, create, rename, remove, and container settings' },
  { key: 'agents', label: 'Agents', hint: 'Runners, goals and prompt modes' },
  { key: 'master', label: 'Master', hint: 'Unattended budgets and orchestration limits' },
  { key: 'knowledge', label: 'Knowledge', hint: 'Project notes, links, graph and search' },
  { key: 'media', label: 'Media', hint: 'Image and video generation backends' },
  { key: 'remote', label: 'Remote', hint: 'Tailscale and Cloudflare setup' },
  { key: 'account', label: 'Account', hint: 'Account, appearance and notifications' },
  { key: 'diagnostics', label: 'Diagnostics', hint: 'Updates, debug logs and audit history' },
  { key: 'help', label: 'Help', hint: 'Core tour and product chapters' },
]

/** Work setup · Integrations · System · Help (UI Flow Q14). */
export const SETTINGS_GROUPS: { id: string; label: string; keys: SettingsSectionKey[] }[] = [
  { id: 'work', label: 'Work setup', keys: ['projects', 'agents', 'master', 'knowledge'] },
  { id: 'integrations', label: 'Integrations', keys: ['media', 'remote'] },
  { id: 'system', label: 'System', keys: ['account', 'diagnostics'] },
  { id: 'help', label: 'Help', keys: ['help'] },
]

/** Ordered section keys for tests and first-load defaults. */
export function settingsSectionOrder(): SettingsSectionKey[] {
  return SETTINGS_GROUPS.flatMap(g => g.keys)
}

// Last-visited section (F10): persisted like other small UI prefs (localStorage,
// proxima.* keys) so reopening Settings returns to where you left off.
export const SETTINGS_SECTION_STORAGE_KEY = 'proxima.settingsSection'

export function getLastSettingsSection(): SettingsSectionKey | null {
  try {
    const value = localStorage.getItem(SETTINGS_SECTION_STORAGE_KEY)
    return SETTINGS_SECTIONS.some(s => s.key === value) ? (value as SettingsSectionKey) : null
  } catch { return null }
}

export function setLastSettingsSection(section: SettingsSectionKey): void {
  try { localStorage.setItem(SETTINGS_SECTION_STORAGE_KEY, section) } catch { /* storage may be unavailable */ }
}

/** Default section when nothing was visited yet: the first menu group (Work setup). */
export function defaultSettingsSection(): SettingsSectionKey {
  return SETTINGS_GROUPS[0].keys[0]
}

export function shouldCloseOpsMigrationForSection(
  section: SettingsSectionKey,
  opsMigrationSlug: string | null | undefined,
): boolean {
  return section !== 'projects' && !!opsMigrationSlug
}

/** Spaced accessible name so title+hint do not smash (AccountAccount…). */
export function settingsMenuItemAriaLabel(label: string, hint: string): string {
  const l = (label || '').trim()
  const h = (hint || '').trim()
  return h ? `${l}. ${h}` : l
}

export function PlatformSupportPanel() {
  const [support, setSupport] = React.useState<PlatformSupport | null>(null)
  const [error, setError] = React.useState('')

  React.useEffect(() => {
    let alive = true
    getPlatformSupport()
      .then(value => { if (alive) setSupport(value) })
      .catch(() => { if (alive) setError('Platform support could not be loaded. See the Linux daily-driver acceptance guide.') })
    return () => { alive = false }
  }, [])

  return <div className="panel platform-support-panel">
    <div className="panel-head">
      <h3>Platform support</h3>
      <span>{support ? `${support.server.label} server` : 'detecting server'}</span>
    </div>
    <p className="muted">Qualified daily-driver target: Linux Mint server with a Linux browser client, including CachyOS, over local access or Tailscale.</p>
    {support && <div className="platform-support-list" aria-label="Platform support levels">
      {support.platforms.map(item => <div className="platform-support-row" key={item.key}>
        <strong>{item.label}</strong>
        <span className={`platform-support-tier ${item.tier}`}>{item.tier === 'supported' ? 'Supported' : 'Experimental'}</span>
        <p>{item.summary}</p>
      </div>)}
    </div>}
    {support && <p className="platform-support-current">This server: <strong>{support.server.label}</strong> <span>{support.server.tier}</span></p>}
    {error && <p className="error-text" role="alert">{error}</p>}
  </div>
}

/** Theme swatch name with selected state for assistive tech. */
export function themeSwatchAriaLabel(label: string, selected: boolean): string {
  const name = (label || '').trim() || 'Theme'
  return selected ? `${name}, selected` : name
}

function DebugLogsPanel({ token }: { token: string }) {
  const [data, setData] = React.useState<DebugLogs | null>(null)
  const [limit, setLimit] = React.useState(240)
  const [busy, setBusy] = React.useState(false)
  const [cancelling, setCancelling] = React.useState(false)
  const [reapingJobs, setReapingJobs] = React.useState(false)
  const [error, setError] = React.useState('')
  const loadSeq = React.useRef(0)
  const actionSeq = React.useRef(0)
  const mountedRef = React.useRef(true)

  React.useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      loadSeq.current += 1
      actionSeq.current += 1
    }
  }, [])

  const load = React.useCallback(async () => {
    const seq = ++loadSeq.current
    setBusy(true)
    setError('')
    try {
      const next = await getDebugLogs(token, limit)
      if (!mountedRef.current || seq !== loadSeq.current) return
      setData(next)
    } catch (e) {
      if (mountedRef.current && seq === loadSeq.current) setError(String(e))
    } finally {
      if (mountedRef.current && seq === loadSeq.current) setBusy(false)
    }
  }, [token, limit])

  React.useEffect(() => { void load() }, [load])

  const runs = data?.runs || []
  const activeRuns = data?.activeRuns || []
  const staleRuns = data?.staleRuns || []
  const orphanedJobs = data?.orphanedJobs || []
  const lastRun = runs[0]
  const lineCount = data?.logs ? data.logs.split('\n').filter(Boolean).length : 0

  async function cancelStaleRuns() {
    if (!staleRuns.length || cancelling) return
    const seq = ++actionSeq.current
    setCancelling(true)
    setError('')
    try {
      await Promise.all(staleRuns.map(r => cancelRun(token, r.id)))
      if (mountedRef.current && seq === actionSeq.current) await load()
    } catch (e) {
      if (mountedRef.current && seq === actionSeq.current) setError(String(e))
    } finally {
      if (mountedRef.current && seq === actionSeq.current) setCancelling(false)
    }
  }

  async function cleanupOrphanedJobs() {
    if (!orphanedJobs.length || reapingJobs) return
    const seq = ++actionSeq.current
    setReapingJobs(true)
    setError('')
    try {
      await reapOrphanedJobs(token)
      if (mountedRef.current && seq === actionSeq.current) await load()
    } catch (e) {
      if (mountedRef.current && seq === actionSeq.current) setError(String(e))
    } finally {
      if (mountedRef.current && seq === actionSeq.current) setReapingJobs(false)
    }
  }

  return <div className="panel debug-panel">
    <div className="panel-head"><h3>Debug logs</h3><span>{busy ? 'loading' : debugLogLineLabel(lineCount)}</span></div>
    <p className="muted">Service journal{data?.serviceUnit ? ` (${data.serviceUnit})` : ''}, queued/running sessions, and recent runs for quick error checks.</p>
    <div className="debug-toolbar">
      <button className="ghost-button" type="button" onClick={() => void load()} disabled={busy}>{busy ? 'Refreshing…' : 'Refresh'}</button>
      <Dropdown value={String(limit)} onChange={v => setLimit(Number(v))} minWidth={130} options={[120, 240, 500, 1000].map(n => ({ value: String(n), label: `${n} lines` }))} />
    </div>
    <div className="debug-summary">
      <div className="debug-stat"><span>Active sessions</span><strong>{data?.rawActiveSessionIds.length ?? 0}</strong><small>{data?.rawActiveSessionIds.join(', ') || 'none'}</small></div>
      <div className="debug-stat"><span>Queued/running</span><strong>{activeRuns.length}</strong><small>{activeRuns.map(r => `#${r.id}`).join(', ') || 'none'}</small></div>
      <div className={`debug-stat ${staleRuns.length ? 'danger' : ''}`}><span>Stale runs</span><strong>{staleRuns.length}</strong><small>{staleRuns.map(r => `#${r.id}`).join(', ') || 'none'}</small></div>
      <div className={`debug-stat ${orphanedJobs.length ? 'danger' : ''}`}><span>Orphaned jobs</span><strong>{orphanedJobs.length}</strong><small>{orphanedJobs.map(j => `#${j.id}`).join(', ') || 'none'}</small></div>
      <div className="debug-stat"><span>Last run</span><strong>{lastRun ? `#${lastRun.id}` : 'none'}</strong><small>{lastRun ? `${lastRun.status} · ${fmtTime(lastRun.created_at)}` : 'No runs yet'}</small></div>
    </div>
    {staleRuns.length > 0 && <div className="debug-stale-action">
      <p className="error-text">Some queued/running records are stale. They no longer count as active sessions; cancel them to clear stuck state.</p>
      <button className="ghost-button danger" type="button" onClick={() => void cancelStaleRuns()} disabled={busy || cancelling}>{cancelling ? 'Cancelling…' : 'Cancel stale runs'}</button>
    </div>}
    {orphanedJobs.length > 0 && <div className="debug-stale-action">
      <p className="error-text">Some workflow jobs are marked running but have no active run. Mark them failed to clear stuck workflow state.</p>
      <button className="ghost-button danger" type="button" onClick={() => void cleanupOrphanedJobs()} disabled={busy || reapingJobs}>{reapingJobs ? 'Cleaning…' : 'Mark orphaned jobs failed'}</button>
      <div className="debug-run-list">
        {orphanedJobs.slice(0, 5).map(j => <div className="debug-run-row" key={j.id}>
          <code>job #{j.id}</code>
          <span className="audit-action danger">{j.status}</span>
          <span title={j.title || j.session_title || ''}>{shortText(j.title || j.session_title || `Session ${j.session_id}`)}</span>
          <span className="muted">step {j.current_step_idx + 1}</span>
        </div>)}
      </div>
    </div>}
    <div className="debug-run-list">
      {runs.slice(0, 8).map(r => <div className="debug-run-row" key={r.id}>
        <code>#{r.id}</code>
        <span className={`audit-action ${/fail|error|cancel/.test(r.status) ? 'danger' : /running|queued/.test(r.status) ? 'accent' : ''}`}>{r.status}</span>
        <span title={r.prompt || r.session_title || ''}>{shortText(r.prompt || r.session_title || `Session ${r.session_id}`)}</span>
        <span className="muted" title={r.heartbeat_at || r.created_at}>{r.heartbeat_at ? fmtTime(r.heartbeat_at) : fmtTime(r.created_at)}</span>
      </div>)}
      {runs.length === 0 && <p className="muted">No recent runs.</p>}
    </div>
    {data?.logError && <p className="error-text">{data.logError}</p>}
    {data?.logHint && !data?.logError && <p className="muted">{data.logHint}</p>}
    {error && <p className="error-text">{error}</p>}
    <pre className="debug-log">{data?.logs || 'No journal output.'}</pre>
  </div>
}

function AuditPanel({ token }: { token: string }) {
  const [entries, setEntries] = React.useState<AuditEntry[]>([])
  const [q, setQ] = React.useState('')
  const [error, setError] = React.useState('')
  const [open, setOpen] = React.useState(false)
  const loadSeq = React.useRef(0)
  const mountedRef = React.useRef(true)

  React.useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      loadSeq.current += 1
    }
  }, [])

  React.useEffect(() => {
    if (!open) {
      loadSeq.current += 1
      return
    }
    const seq = ++loadSeq.current
    setError('')
    listAudit(token)
      .then(b => {
        if (mountedRef.current && seq === loadSeq.current) setEntries(b.entries)
      })
      .catch(e => {
        if (mountedRef.current && seq === loadSeq.current) setError(String(e))
      })
  }, [token, open])

  const ql = q.trim().toLowerCase()
  const rows = ql ? entries.filter(e => `${e.actor} ${e.action} ${e.target_type} ${e.target_id} ${e.metadata}`.toLowerCase().includes(ql)) : entries

  return <div className="panel"><div className="panel-head"><h3>Audit log</h3><span>owner</span></div>
    <p className="muted">Every run, file change, settings test and owner action in this workspace.</p>
    <button className="ghost-button" onClick={() => setOpen(true)}>Open audit log</button>
    {open && <div className="modal-scrim" onClick={() => setOpen(false)}><div className="modal-card audit-modal" onClick={e => e.stopPropagation()}>
      <div className="audit-modal-head"><h3>Audit log <span className="muted">({entries.length})</span></h3><button className="icon-button" aria-label="Close" onClick={() => setOpen(false)}>✕</button></div>
      <input className="ui-select audit-search" placeholder="Filter by actor, action, target…" value={q} onChange={e => setQ(e.target.value)} />
      <div className="audit-list scrollable">
        {rows.length === 0 && <p className="muted">No entries.</p>}
        {rows.map(e => {
          const meta = formatAuditMeta(e.metadata)
          return <div className="audit-row" key={e.id}>
            <span className="audit-time">{fmtTime(e.created_at)}</span>
            <span className="audit-actor">{e.actor || 'system'}</span>
            <span className={`audit-action ${auditTone(e.action)}`}>{e.action}</span>
            <span className="audit-target" title={`${e.target_type}:${e.target_id}`}>{e.target_type}:{e.target_id}</span>
            {meta ? <span className="audit-meta" title={e.metadata}>{meta}</span> : <span />}
          </div>
        })}
      </div>
      {error && <p className="error-text">{error}</p>}
    </div></div>}
  </div>
}

/** Image and video generation are one provider family: identical fields (provider,
 * endpoint base URL, API key, model), identical base-URL semantics (the API root,
 * no endpoint path), identical save/test round-trip. One card component serves
 * both so the two can never drift apart. */
type MediaPanelSpec<T extends MediaGenSettings = MediaGenSettings> = {
  title: string
  blurb: string
  defaultProvider: string
  endpointPlaceholder: string
  modelPlaceholder: (provider: string) => string
  load: (token: string) => Promise<T>
  save: (token: string, body: MediaGenSettingsUpdate) => Promise<unknown>
  test: (token: string, body: MediaGenSettingsUpdate) => Promise<MediaGenTestResult>
  /** Status line shown right after loading (before any test) - e.g. Codex login. */
  loadedStatus?: (cfg: T) => string
}

const IMAGE_PANEL: MediaPanelSpec<ImageGenSettings> = {
  title: 'Image generation',
  blurb: 'Image generation can use Codex/ChatGPT OAuth, Higgsfield, or an OpenAI-compatible endpoint. Chat stays on ACP; this only changes the image backend.',
  defaultProvider: 'codex',
  endpointPlaceholder: 'https://api.openai.com/v1',
  modelPlaceholder: provider =>
    provider === 'higgsfield' ? 'nano_banana_2' : 'gpt-image-1 or provider model id',
  load: getImageGenSettings,
  save: saveImageGenSettings,
  test: testImageGenSettings,
  loadedStatus: cfg => {
    const cr = cfg.codexReady
    return cr ? (cr.ready ? 'Codex ready — logged in.' : cr.detail) : ''
  },
}

const VIDEO_PANEL: MediaPanelSpec<VideoGenSettings> = {
  title: 'Video generation',
  blurb: 'Generate clips with /video in chat. Point this at any OpenAI-compatible video endpoint; Proxima submits the job and polls it until the clip is ready.',
  defaultProvider: 'openai-compatible',
  endpointPlaceholder: 'https://api.openai.com/v1',
  modelPlaceholder: () => 'sora-2, xai/grok-imagine-video, or provider model id',
  load: getVideoGenSettings,
  save: saveVideoGenSettings,
  test: testVideoGenSettings,
}

/** Settings → Media: the Video generation card sits directly below Image generation. */
export function MediaGenerationPanels({ token }: { token: string }) {
  return <>
    <MediaGenerationPanel token={token} spec={IMAGE_PANEL} />
    <MediaGenerationPanel token={token} spec={VIDEO_PANEL} />
  </>
}

function MediaGenerationPanel<T extends MediaGenSettings>({ token, spec }: { token: string; spec: MediaPanelSpec<T> }) {
  const [cfg, setCfg] = React.useState<T | null>(null)
  const [provider, setProvider] = React.useState(spec.defaultProvider)
  const [baseUrl, setBaseUrl] = React.useState('')
  const [model, setModel] = React.useState('')
  const [apiKey, setApiKey] = React.useState('')
  const [busy, setBusy] = React.useState<'load' | 'save' | 'test' | null>('load')
  const [status, setStatus] = React.useState('')
  const [err, setErr] = React.useState('')
  const requestSeq = React.useRef(0)
  const mountedRef = React.useRef(true)

  React.useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      requestSeq.current += 1
    }
  }, [])

  /** Reload after save without clobbering the 'Saved.' confirmation. */
  const load = React.useCallback(async (loadedStatus?: string) => {
    const seq = ++requestSeq.current
    setBusy('load'); setErr('')
    try {
      const c = await spec.load(token)
      if (!mountedRef.current || seq !== requestSeq.current) return
      setCfg(c); setProvider(c.provider || c.defaultProvider || spec.defaultProvider); setBaseUrl(c.baseUrl || ''); setModel(c.model || ''); setApiKey('')
      setStatus(loadedStatus ?? (spec.loadedStatus?.(c) || ''))
    } catch (e) { if (mountedRef.current && seq === requestSeq.current) setErr(String(e)) } finally { if (mountedRef.current && seq === requestSeq.current) setBusy(null) }
  }, [token, spec])
  React.useEffect(() => { void load() }, [load])

  const selected = cfg?.providers.find(p => p.id === provider)
  const isHttp = selected?.kind === 'http'
  // Login-based kinds ('codex', 'auto') pick their own model; the rest take an id.
  const showModel = selected?.kind === 'http' || selected?.kind === 'oauth' || selected?.kind === 'higgsfield'
  const needsKey = !!selected?.requiresKey
  const save = async () => {
    const seq = ++requestSeq.current
    setBusy('save'); setErr('')
    try {
      await spec.save(token, { provider, baseUrl: isHttp ? baseUrl.trim() : null, model: showModel ? model.trim() : null, apiKey: needsKey ? apiKey.trim() || null : null })
      if (!mountedRef.current || seq !== requestSeq.current) return
      await load('Saved.')
    } catch (e) { if (mountedRef.current && seq === requestSeq.current) setErr(String(e)) } finally { if (mountedRef.current && seq === requestSeq.current) setBusy(null) }
  }
  const test = async () => {
    const seq = ++requestSeq.current
    setBusy('test'); setErr(''); setStatus('')
    try {
      const r = await spec.test(token, { provider, baseUrl: isHttp ? baseUrl.trim() : null, model: showModel ? model.trim() : null, apiKey: needsKey ? apiKey.trim() || null : null })
      if (!mountedRef.current || seq !== requestSeq.current) return
      const ok = r.ok ?? r.ready ?? false
      setStatus(`${ok ? 'Ready' : 'Not ready'} — ${r.detail}`)
    } catch (e) { if (mountedRef.current && seq === requestSeq.current) setErr(String(e)) } finally { if (mountedRef.current && seq === requestSeq.current) setBusy(null) }
  }

  return <div className="panel">
    <div className="panel-head"><h3>{spec.title}</h3><span>{selected?.displayName || 'endpoint'}</span></div>
    <p className="muted">{spec.blurb}</p>
    {cfg?.providerNote && <p className="settings-provider-note">{cfg.providerNote}</p>}
    {busy === 'load' && <p className="muted">Loading…</p>}
    {cfg && <div className="settings-rows">
      <span className="srow-label">Provider</span>
      <Dropdown value={provider} onChange={v => { setProvider(v); const p = cfg.providers.find(x => x.id === v); setBaseUrl(p?.defaultBaseUrl || ''); setModel(''); setStatus('') }} minWidth={260} options={cfg.providers.map(p => ({ value: p.id, label: p.displayName }))} />
      <span className="srow-label">Status</span>
      <span className={status.startsWith('Ready') || status.includes('ready') ? 'ok-text' : 'muted'}>{status || (cfg.hasApiKey ? 'API key saved.' : 'Not tested yet.')}</span>
      {isHttp && <>
        <span className="srow-label">Endpoint</span>
        <input className="ui-select" placeholder={spec.endpointPlaceholder} value={baseUrl} onChange={e => setBaseUrl(e.target.value)} />
      </>}
      {showModel && <>
        <span className="srow-label">Model</span>
        <input className="ui-select" placeholder={spec.modelPlaceholder(provider)} value={model} onChange={e => setModel(e.target.value)} />
      </>}
      {needsKey && <>
        <span className="srow-label">API key</span>
        <input className="ui-select" type="password" placeholder={cfg.hasApiKey ? 'Saved — leave blank to keep existing key' : 'Paste API key'} value={apiKey} onChange={e => setApiKey(e.target.value)} />
      </>}
    </div>}
    {selected?.note && <p className="muted">{selected.note}</p>}
    <div className="settings-actions">
      <button className="ghost-button" onClick={() => void test()} disabled={!!busy}>{busy === 'test' ? 'Testing…' : 'Test connection'}</button>
      <button className="primary-button" onClick={() => void save()} disabled={!!busy}>{busy === 'save' ? 'Saving…' : 'Save provider'}</button>
    </div>
    {err && <p className="error-text">{err}</p>}
  </div>
}

function RemoteAccessGuide() {
  return <div className="panel remote-guide">
    <div className="panel-head"><h3>Remote access</h3><span>setup guide</span></div>
    <div className="remote-guide-body">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={{ a: props => <a {...props} target="_blank" rel="noreferrer" /> }}>{remoteAccessGuide}</ReactMarkdown>
    </div>
  </div>
}

function ChangePasswordPanel({ token, onTokenChange }: { token: string; onTokenChange: (t: string) => void }) {
  const [cur, setCur] = React.useState('')
  const [next, setNext] = React.useState('')
  const [confirm, setConfirm] = React.useState('')
  const [busy, setBusy] = React.useState(false)
  const [msg, setMsg] = React.useState<{ ok: boolean; text: string } | null>(null)
  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setMsg(null)
    if (next.length < 8) { setMsg({ ok: false, text: 'New password must be at least 8 characters.' }); return }
    if (next !== confirm) { setMsg({ ok: false, text: 'New passwords don’t match.' }); return }
    setBusy(true)
    try {
      const s = await changePassword(token, cur, next)
      onTokenChange(s.token)  // old session was revoked; adopt the fresh one
      setCur(''); setNext(''); setConfirm('')
      setMsg({ ok: true, text: 'Password changed. Other devices were signed out.' })
    } catch (err) {
      setMsg({ ok: false, text: err instanceof ApiError && err.status === 401 ? 'Current password is incorrect.' : 'Could not change the password.' })
    } finally { setBusy(false) }
  }
  return <div className="panel"><div className="panel-head"><h3>Password</h3><span>security</span></div>
    <form className="settings-rows auth-change-form" onSubmit={submit}>
      {/* Hidden username satisfies password-manager / a11y heuristics for a single-owner account. */}
      <input type="text" name="username" autoComplete="username" value="owner" readOnly tabIndex={-1} aria-hidden="true" className="sr-only" />
      <input className="auth-input" type="password" name="current-password" placeholder="Current password" aria-label="Current password" value={cur} onChange={e => setCur(e.target.value)} autoComplete="current-password" />
      <input className="auth-input" type="password" name="new-password" placeholder="New password" aria-label="New password" value={next} onChange={e => setNext(e.target.value)} autoComplete="new-password" />
      <input className="auth-input" type="password" name="confirm-password" placeholder="Confirm new password" aria-label="Confirm new password" value={confirm} onChange={e => setConfirm(e.target.value)} autoComplete="new-password" />
      {msg && <p className={msg.ok ? 'ok-text' : 'auth-error'} role={msg.ok ? 'status' : 'alert'}>{msg.text}</p>}
      <button className="primary-button" type="submit" disabled={busy || !cur || !next}>{busy ? 'Changing…' : 'Change password'}</button>
    </form>
  </div>
}

function MasterSettingsPanel({ token }: { token: string }) {
  const [settings, setSettings] = React.useState<MasterSettings | null>(null)
  const [turns, setTurns] = React.useState('20')
  const [wallMinutes, setWallMinutes] = React.useState('240')
  const [tokens, setTokens] = React.useState('')
  const [busy, setBusy] = React.useState<'load' | 'save' | null>('load')
  const [message, setMessage] = React.useState<{ ok: boolean; text: string } | null>(null)
  React.useEffect(() => {
    let alive = true
    getMasterSettings(token).then(value => {
      if (!alive) return
      setSettings(value); setTurns(String(value.budget_turns)); setWallMinutes(String(Math.round(value.budget_wall_seconds / 60))); setTokens(value.budget_tokens == null ? '' : String(value.budget_tokens))
    }).catch(err => { if (alive) setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) }) }).finally(() => { if (alive) setBusy(null) })
    return () => { alive = false }
  }, [token])
  const save = async (event: React.FormEvent) => {
    event.preventDefault()
    if (busy) return
    const turnValue = Number(turns), wallValue = Number(wallMinutes), tokenValue = tokens.trim() ? Number(tokens) : null
    if (!Number.isInteger(turnValue) || turnValue < 1 || turnValue > 200) { setMessage({ ok: false, text: 'Turn limit must be a whole number from 1 to 200.' }); return }
    if (!Number.isInteger(wallValue) || wallValue < 5 || wallValue > 1440) { setMessage({ ok: false, text: 'Wall-clock limit must be 5 to 1,440 minutes.' }); return }
    if (tokenValue != null && (!Number.isInteger(tokenValue) || tokenValue < 1)) { setMessage({ ok: false, text: 'Token budget must be a positive whole number or left empty.' }); return }
    setBusy('save'); setMessage(null)
    try {
      const value = await saveMasterSettings(token, { budget_turns: turnValue, budget_wall_seconds: wallValue * 60, budget_tokens: tokenValue } as Partial<MasterSettings>)
      setSettings(value); setMessage({ ok: true, text: 'Master budgets saved. They apply on the next supervisor tick.' })
    } catch (err) { setMessage({ ok: false, text: err instanceof Error ? err.message : String(err) }) }
    finally { setBusy(null) }
  }
  if (busy === 'load' && !settings) return <div className="panel settings-loading" role="status"><span className="ui-spinner" /> Loading Master settings…</div>
  const policy = settings?.graph_policy
  return <>
    <div className="panel"><div className="panel-head"><h3>Unattended budgets</h3><span>{settings?.unattended ? 'currently on' : 'currently off'}</span></div>
      <p className="muted">Master can start queued work unattended only after you opt in on the desk. Turn and wall-clock caps always apply. The token cap applies when the backing runner reports usage.</p>
      <form className="settings-rows master-settings-form" onSubmit={save}>
        <label><span className="srow-label">Turn limit</span><input type="number" min="1" max="200" step="1" value={turns} onChange={event => setTurns(event.target.value)} disabled={!!busy} /></label>
        <label><span className="srow-label">Wall-clock minutes</span><input type="number" min="5" max="1440" step="5" value={wallMinutes} onChange={event => setWallMinutes(event.target.value)} disabled={!!busy} /></label>
        <label><span className="srow-label">Token budget (optional)</span><input type="number" min="1" step="1000" value={tokens} onChange={event => setTokens(event.target.value)} disabled={!!busy} placeholder="No token cap when unavailable" /></label>
        {message && <p className={message.ok ? 'ok-text' : 'auth-error'} role={message.ok ? 'status' : 'alert'}>{message.text}</p>}
        <button type="submit" className="primary-button" disabled={!!busy}>{busy === 'save' ? 'Saving…' : 'Save budgets'}</button>
      </form>
    </div>
    {policy && <div className="panel"><div className="panel-head"><h3>Graph context policy</h3><span>{policy.local_only ? 'local-only' : 'egress opt-in set'}</span></div>
      <p className="muted">{policy.description}</p>
      <p className="muted">Default backend: <code>{policy.semantic_backend_default}</code>. Cloud semantic egress: {policy.semantic_egress_enabled ? 'opt-in flag set (still refused until a future adapter)' : 'disabled'}.</p>
    </div>}
  </>
}

const HELP_CHAPTERS = [
  { id: 'core', title: 'Primary loop', summary: 'Chat → Tasks → Workflows → Archive, with Master as the delegate side path.' },
  { id: 'chat', title: 'Chat', summary: 'Hands-on work with one agent: send prompts, watch tools, open deliverables.' },
  { id: 'master', title: 'Master', summary: 'Delegate outcomes; up to three workers; unattended budgets stay opt-in.' },
  { id: 'tasks', title: 'Tasks', summary: 'Watch durable jobs run, review changes, and open task workspaces.' },
  { id: 'workflows', title: 'Workflows', summary: 'Save plans as templates, schedule runs, and author on the graph canvas.' },
  { id: 'artifacts', title: 'Artifacts', summary: 'The gallery of produced work, plus durable deliverables, versions, lineage, and the shared ArtifactViewer.' },
  { id: 'design', title: 'Design', summary: 'Create and review visual scenes when Design Studio is enabled.' },
  { id: 'projects', title: 'Projects & tools', summary: 'Linked folders, work areas, Terminal, and app Preview.' },
  { id: 'agents', title: 'Agents', summary: 'Bring your own runner, choose profiles, models, skills, and tools.' },
  { id: 'remote', title: 'Remote & safety', summary: 'Owner password, loopback/Tailscale posture, audit history, checkpoints, and satpam.' },
  { id: 'settings', title: 'Settings', summary: 'Appearance, budgets, media providers, diagnostics, and update controls.' },
] as const

function HelpToursPanel({ token }: { token: string }) {
  const [chapter, setChapter] = React.useState<(typeof HELP_CHAPTERS)[number] | null>(null)
  const [busy, setBusy] = React.useState(false)
  const replayCore = async () => {
    setBusy(true)
    localStorage.removeItem(LOCAL_CORE_TOUR_DONE)
    try {
      await saveMasterSettings(token, { tour_core_done: false } as Partial<MasterSettings>)
    } catch { /* Replay still opens now; completion can be persisted when the tour closes. */ }
    finally { window.dispatchEvent(new CustomEvent('proxima:tour-core')); setBusy(false) }
  }
  const chapters = HELP_CHAPTERS
  return <div className="panel"><div className="panel-head"><h3>Product tours</h3><span>{chapters.length} chapters</span></div>
    <p className="muted">Start with the short core tour, then open any chapter when you need the full product map.</p>
    <button type="button" className="primary-button" disabled={busy} onClick={() => void replayCore()}>{busy ? 'Opening…' : 'Replay core tour'}</button>
    <div className="help-chapters">{chapters.map(item => {
      return <button type="button" key={item.id} className={chapter?.id === item.id ? 'active' : ''} onClick={() => setChapter(item)}><strong>{item.title}</strong><span>{item.summary}</span></button>
    })}</div>
    {chapter && <article className="help-chapter" aria-live="polite"><span className="eyebrow">Chapter</span><h3>{chapter.title}</h3><p>{chapter.summary}</p><p className="muted">Use the left navigation for primary destinations. Terminal and Preview stay in the tools rail so the current workspace remains visible. Review or permission decisions always return to their owning surface through Attention.</p></article>}
  </div>
}

export function SettingsScreen({ token, projects, activeProject, opsMigrationSlug, onActiveProject, onOpenOpsMigration, onCloseOpsMigration, runners, runnerReadiness, onRefresh, onTokenChange, updateStatus, updateChecking, onCheckUpdates, onOpenUpdate, onOpenProfiles, initialSection }: { token: string; user: User; profiles: Profile[]; projects: Project[]; activeProject: Project | null; opsMigrationSlug?: string | null; onActiveProject: (project: Project) => void; onOpenOpsMigration?: (project: Project) => void; onCloseOpsMigration?: () => void; runners: Runner[]; runnerReadiness?: RunnerReadinessMap | null; onRefresh: () => Promise<void>; onTokenChange: (t: string) => void; updateStatus?: UpdateStatus | null; updateChecking?: boolean; onCheckUpdates?: () => void | Promise<void>; onOpenUpdate?: () => void; onOpenProfiles?: () => void; initialSection?: SettingsSectionKey }) {
  const [activeSection, setActiveSection] = React.useState<SettingsSectionKey>(initialSection ?? getLastSettingsSection() ?? defaultSettingsSection())
  React.useEffect(() => { if (initialSection) setActiveSection(initialSection) }, [initialSection])
  const [theme, setTheme] = React.useState<ThemeKey>(getTheme())
  const [font, setFont] = React.useState<FontKey>(getFont())
  const [fontSize, setFontSize] = React.useState<number>(getFontSize())
  const [notif, setNotif] = React.useState(notifyEnabled())
  const [notifBusy, setNotifBusy] = React.useState(false)
  const [notifHint, setNotifHint] = React.useState<string | null>(
    () => (notifyBlocked() ? notifyEnableFailureHint('denied') : null),
  )
  const [goalMax, setGoalMax] = React.useState(getGoalMaxIter())
  const mountedRef = React.useRef(true)
  const notifSeq = React.useRef(0)

  React.useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      notifSeq.current += 1
    }
  }, [])

  async function toggleNotif() {
    if (notifBusy) return
    if (notif) {
      setNotifyPref(false)
      setNotif(false)
      setNotifHint(null)
      return
    }
    // Already blocked by the browser — don't pretend the toggle can succeed.
    if (notifyBlocked()) {
      setNotifHint(notifyEnableFailureHint('denied'))
      return
    }
    const seq = ++notifSeq.current
    setNotifBusy(true)
    setNotifHint(null)
    try {
      const next = await enableNotifications()
      if (!mountedRef.current || seq !== notifSeq.current) return
      setNotif(next)
      if (!next) setNotifHint(notifyEnableFailureHint())
    } finally {
      if (mountedRef.current && seq === notifSeq.current) setNotifBusy(false)
    }
  }

  const goalOptions = [3, 5, 8, 12, 20]
  const settingsSections = SETTINGS_SECTIONS
  const effectiveSection = settingsSections.some(section => section.key === activeSection)
    ? activeSection
    : 'account'
  const activeMeta = settingsSections.find(s => s.key === effectiveSection) ?? settingsSections[0]
  const selectSection = (section: SettingsSectionKey) => {
    if (shouldCloseOpsMigrationForSection(section, opsMigrationSlug)) {
      onCloseOpsMigration?.()
    }
    setLastSettingsSection(section)
    setActiveSection(section)
  }

  const sourceLink = <a className="ghost-button" href="https://github.com/labsiqbal/proxima" target="_blank" rel="noopener noreferrer">Source code · AGPL-3.0</a>
  const updatesPanel = <div className="panel"><div className="panel-head"><h3>Updates</h3><span>releases</span></div>
    <div className="settings-updates">
      <strong>Proxima v{updateStatus?.current_version ?? '…'}</strong>
      {updateStatus?.update_available && updateStatus.latest
        ? <button type="button" className="primary-button" onClick={onOpenUpdate}>Update to v{updateStatus.latest.version}</button>
        : <span className="muted">{updateStatus ? `Up to date${updateStatus.checked_at ? ` · checked ${new Date(updateStatus.checked_at).toLocaleString()}` : ' · not checked yet'}` : 'Loading…'}</span>}
      <button type="button" className="ghost-button" onClick={() => void onCheckUpdates?.()} disabled={!!updateChecking}>{updateChecking ? 'Checking…' : 'Check for updates'}</button>
      {/* AGPL §13: network users must be able to get the source of the running app. */}
      {sourceLink}
    </div></div>
  const appearancePanel = <div className="panel"><div className="panel-head"><h3>Appearance</h3><span>theme &amp; font</span></div><p className="eyebrow">Theme</p><div className="theme-grid" role="group" aria-label="Theme">{THEMES.map(t => {
    const selected = theme === t.key
    return <button key={t.key} className={`theme-swatch ${selected ? 'active' : ''}`} onClick={() => { applyTheme(t.key); setTheme(t.key) }} title={t.label} type="button" aria-pressed={selected} aria-label={themeSwatchAriaLabel(t.label, selected)}><span className="swatch-pv" style={{ background: t.surface }} aria-hidden="true"><i style={{ background: t.accent }} /></span><small aria-hidden="true">{t.label}</small></button>
  })}</div><div className="settings-rows"><span className="srow-label">Font</span><Dropdown value={font} onChange={f => { applyFont(f as FontKey); setFont(f as FontKey) }} minWidth={220} options={FONTS.map(f => ({ value: f.key, label: f.label }))} /><span className="srow-label">Font size</span><div className="fontsize-slider"><input type="range" name="font-size" min={FONT_SIZE_MIN} max={FONT_SIZE_MAX} step={0.5} value={fontSize} onChange={e => { const px = Number(e.target.value); applyFontSize(px); setFontSize(px) }} aria-label="Font size" aria-valuetext={`${fontSize} pixels`} /><span className="fontsize-value" aria-hidden="true">{fontSize}px</span></div></div></div>
  const notifBlocked = notifyBlocked()
  const notificationsPanel = <div className="panel"><div className="panel-head"><h3>Notifications</h3><span>desktop</span></div><p className="muted">Get a desktop alert when an agent finishes a chat or task while this tab is in the background.</p>{notifySupported() ? <>
    <button
      type="button"
      className={`toggle-pill ${notif ? 'on' : ''}${notifBlocked && !notif ? ' blocked' : ''}`}
      onClick={() => void toggleNotif()}
      disabled={notifBusy}
      aria-pressed={notif}
      aria-label={notifBlocked && !notif ? 'Desktop notifications blocked by browser' : `Desktop notifications ${notif ? 'on' : 'off'}`}
    ><span className="toggle-knob" aria-hidden="true" />{notifBusy ? 'Requesting…' : notif ? 'On' : notifBlocked ? 'Blocked' : 'Off'}</button>
    {notifHint && <p className="auth-error" role="alert">{notifHint}</p>}
  </> : <p className="muted">Not supported in this browser.</p>}</div>
  const goalsPanel = <><div className="panel"><div className="panel-head"><h3>Agent goals</h3><span>/goal loop</span></div><p className="muted">Maximum autonomous iterations before a goal loop stops itself.</p><div className="seg sm">{goalOptions.map(n => <button key={n} className={goalMax === n ? 'active' : ''} onClick={() => { setGoalMaxIter(n); setGoalMax(n) }}>{n}</button>)}</div></div><TurnQuotaPanel token={token} /><SatpamPanel token={token} /><PermissionsPanel token={token} /></>

  const content = effectiveSection === 'account'
    ? <><ChangePasswordPanel token={token} onTokenChange={onTokenChange} />{appearancePanel}{notificationsPanel}</>
    : effectiveSection === 'projects'
      ? <div className="settings-projects"><ProjectsScreen token={token} projects={projects} activeProject={activeProject} opsMigrationSlug={opsMigrationSlug} onActiveProject={onActiveProject} onOpenOpsMigration={onOpenOpsMigration} onCloseOpsMigration={onCloseOpsMigration} onRefresh={onRefresh} /></div>
    : effectiveSection === 'master'
      ? <MasterSettingsPanel token={token} />
    : effectiveSection === 'agents'
      ? <>{onOpenProfiles && <p className="muted">This section holds runner &amp; goal settings. <button type="button" className="link-button" onClick={onOpenProfiles}>Manage agent personas, runners &amp; skills in Agents →</button></p>}<RunnersScreen token={token} runners={runners} runnerReadiness={runnerReadiness} onRefresh={onRefresh} /><CustomSkillRootsPanel token={token} /><RecommendedToolsPanel token={token} />{goalsPanel}<CollaborationSettingsPanel token={token} /></>
      : effectiveSection === 'knowledge'
        ? <WikiScreen token={token} projects={projects} activeProject={activeProject} onActiveProject={onActiveProject} />
        : effectiveSection === 'media'
        ? <MediaGenerationPanels token={token} />
        : effectiveSection === 'remote'
          ? <RemoteAccessGuide />
          : effectiveSection === 'help'
            ? <HelpToursPanel token={token} />
            : <><PlatformSupportPanel />{updatesPanel}<DebugLogsPanel token={token} /><AuditPanel token={token} /></>

  return <section className="settings-view">
    <aside className="settings-menu" aria-label="Settings sections">
      <p className="eyebrow">Settings</p>
      <div className="settings-menu-list">
        {SETTINGS_GROUPS.map(group => {
          const items = group.keys
            .map(key => settingsSections.find(s => s.key === key))
            .filter((s): s is (typeof SETTINGS_SECTIONS)[number] => !!s)
          return <div className="settings-menu-group" key={group.id} role="group" aria-label={group.label}>
            <p className="settings-menu-group-label">{group.label}</p>
            {items.map(section => <button
              key={section.key}
              type="button"
              className={`settings-menu-item ${effectiveSection === section.key ? 'active' : ''}`}
              onClick={() => selectSection(section.key)}
              aria-current={effectiveSection === section.key ? 'page' : undefined}
              aria-label={settingsMenuItemAriaLabel(section.label, section.hint)}
              title={section.hint}
            >
              <span className="settings-menu-item-label">{section.label}</span>
            </button>)}
          </div>
        })}
      </div>
    </aside>
    <div className="settings-content" aria-live="polite">
      {effectiveSection !== 'projects' && (
        <div className="settings-content-head">
          <h2>{activeMeta.label}</h2>
          <p className="muted">{activeMeta.hint}</p>
        </div>
      )}
      {content}
    </div>
  </section>
}
