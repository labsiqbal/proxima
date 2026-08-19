import React from 'react'
import { createStage, getStages, setActiveStage } from '../../api/stages'
import type { IcmStagesState } from '../../api/stages'
import type { Project } from '../../types'

// ICM stage contracts (model 3): the project's optional execution stages,
// listed on its Settings card straight from the Ops folder scan. Stages are
// opt-in - a project without any runs ad-hoc exactly as before, and the panel
// says so in one honest line. The one decision here belongs to the owner:
// which stage's contract is active (or none). A stage name is plain text on
// purpose - its CONTEXT.md is an ordinary file, read and edited in the Files
// surface; no editor is duplicated here.

export function ProjectStages({ token, project }: {
  token: string
  project: Project
}) {
  const [state, setState] = React.useState<IcmStagesState | null>(null)
  const [error, setError] = React.useState('')
  // The slug whose set/unset is in flight, or 'new' while scaffolding - one
  // row's spinner never freezes the rest of the panel.
  const [busy, setBusy] = React.useState<string | null>(null)
  const [newName, setNewName] = React.useState('')
  const mounted = React.useRef(true)

  React.useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  React.useEffect(() => {
    let cancelled = false
    getStages(token, project.slug)
      .then(body => { if (!cancelled) setState(body) })
      .catch(cause => {
        if (!cancelled) setError(`Could not load stages: ${cause instanceof Error ? cause.message : String(cause)}`)
      })
    return () => { cancelled = true }
  }, [token, project.slug])

  async function run(key: string, call: () => Promise<IcmStagesState>) {
    if (busy != null) return
    setBusy(key)
    setError('')
    try {
      const body = await call()
      if (mounted.current) setState(body)
    } catch (cause) {
      if (mounted.current) setError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      if (mounted.current) setBusy(null)
    }
  }

  const activate = (slug: string) => run(slug, () => setActiveStage(token, project.slug, slug))
  const deactivate = (slug: string) => run(slug, () => setActiveStage(token, project.slug, null))

  async function scaffold(event: React.FormEvent) {
    event.preventDefault()
    const name = newName.trim()
    if (!name) return
    await run('new', () => createStage(token, project.slug, name))
    if (mounted.current) setNewName('')
  }

  // A failed load is honest and inert: the reason, and nothing to click.
  if (error && !state) {
    return <div className="stages-panel">
      <p className="eyebrow">Stages</p>
      <p className="error-text" role="alert">{error}</p>
    </div>
  }

  return <div className="stages-panel">
    <p className="eyebrow">Stages</p>
    {error && <p className="error-text" role="alert">{error}</p>}
    {!state && <p className="muted">Loading…</p>}
    {state && state.stages.length === 0 && <p className="muted stages-empty">
      No stages yet — work runs ad-hoc. Add one when the flow is designed.
    </p>}
    {state && state.stages.length > 0 && <ul className="stages-list">
      {state.stages.map(stage => {
        const active = state.active === stage.slug
        const saving = busy === stage.slug
        return <li className={`stages-row${active ? ' stages-row-active' : ''}`} key={stage.slug}>
          <span className="stages-row-label">
            <code className="stages-nn">{stage.nn}</code>
            <span className="stages-name">{stage.name}</span>
            {stage.has_contract && <span className="pill stages-pill" title="CONTEXT.md contract on disk">contract</span>}
            {active && <span className="pill stages-pill stages-active">Active</span>}
          </span>
          {active
            ? <button
                type="button"
                className="ghost-button stages-row-action"
                aria-label={`Unset active stage ${stage.name}`}
                disabled={busy != null}
                onClick={() => void deactivate(stage.slug)}
              >
                {saving ? 'Saving…' : 'Unset active'}
              </button>
            : <button
                type="button"
                className="ghost-button stages-row-action"
                aria-label={`Set active stage ${stage.name}`}
                disabled={busy != null}
                onClick={() => void activate(stage.slug)}
              >
                {saving ? 'Saving…' : 'Set active'}
              </button>}
        </li>
      })}
    </ul>}
    {state && <form className="stages-new" onSubmit={scaffold}>
      <input
        value={newName}
        disabled={busy != null}
        placeholder="Stage name"
        aria-label="New stage name"
        onChange={event => setNewName(event.target.value)}
      />
      <button type="submit" className="ghost-button" disabled={busy != null || !newName.trim()}>
        {busy === 'new' ? 'Adding…' : 'New stage'}
      </button>
    </form>}
  </div>
}
