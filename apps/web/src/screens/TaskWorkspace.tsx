import React from 'react'
import type {
  Container,
  ContainerAreas,
  Job,
  JobStatus,
  JobStep,
  Project,
} from '../types'
import { getJob, approveJob, deleteJob } from '../api/jobs'
import { ChangesReview } from '../components/tasks/ChangesReview'
import { MasterDecisionCard } from '../components/master/MasterDecisionCard'
import { SatpamCard } from '../components/tasks/SatpamCard'
import { MessageContent } from '../components/chat/MessageContent'
import { confirmDialog } from '../components/ui/Dialog'
import { IconTrash } from '../components/shell/icons'

import { retargetFile, type Artifact } from '../api/files'
import { stripQuestionForms } from '../components/chat/questionForm'
import { usePolling } from '../hooks/usePolling'
import { useEventStream } from '../hooks/useEventStream'
import { projectRun } from '../lib/runProjection'
import {
  areaDisplayLabel,
  projectIdentityLabel,
} from '../components/master/projectContext'

const ART_ICON: Record<string, string> = { design: '🎨', image: '🖼', app: '▶', page: '🌐', doc: '📄', file: '📎' }
const StatusPill = ({ status }: { status: JobStatus | JobStep['status'] }) => <span className={`job-pill ${status}`}>{status}</span>

type TaskOwningProject = {
  id?: number
  slug: string
  name: string
  identity_label?: string | null
}

export function TaskWorkspace({
  token,
  jobId,
  onBack,
  onChanged,
  designStudioEnabled = false,
  onOpenDesign,
  onOpenFile,
  onOpenJob,
  onOpenMaster,
  projects = [],
  containers = [],
  areasByContainer = {},
  owningProject: owningProjectOverride,
  selectedWorkProject = null,
  owningAreaLabel: owningAreaLabelOverride,
  initialJob = null,
  onResolved,
}: {
  token: string
  jobId: number
  onBack: () => void
  onChanged?: () => void
  designStudioEnabled?: boolean
  onOpenDesign?: (id: string, projectSlug?: string | null) => void
  onOpenFile?: (slug: string, path: string, target?: Artifact['target']) => void
  onOpenJob?: (id: number, engine?: string) => void
  onOpenMaster?: (originMessageId: number | null) => void
  projects?: Project[]
  containers?: Container[]
  areasByContainer?: Record<number, ContainerAreas>
  owningProject?: TaskOwningProject | null
  selectedWorkProject?: Project | null
  owningAreaLabel?: string | null
  initialJob?: Job | null
  onResolved?: (job: Job) => void
}) {
  const [job, setJob] = React.useState<Job | null>(
    initialJob?.id === jobId ? initialJob : null,
  )
  const [sel, setSel] = React.useState(0)        // which step node is selected (shown on the right)
  const [edited, setEdited] = React.useState('')
  const [error, setError] = React.useState('')
  const [busyAction, setBusyAction] = React.useState<'approve' | 'delete' | null>(null)
  const seeded = React.useRef<number | null>(null)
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
    try {
      const next = await getJob(token, jobId)
      if (mountedRef.current && seq === loadSeq.current) setJob(next)
    } catch (e) {
      if (mountedRef.current && seq === loadSeq.current) setError(String(e))
    }
  }, [token, jobId])
  React.useEffect(() => {
    loadSeq.current += 1
    actionSeq.current += 1
    setJob(initialJob?.id === jobId ? initialJob : null)
    setSel(0)
    setEdited('')
    setError('')
    setBusyAction(null)
    seeded.current = null
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [jobId])
  React.useEffect(() => { void load() }, [load])
  React.useEffect(() => {
    if (job) onResolved?.(job)
  }, [job, onResolved])

  // Every external Task mutation publishes one durable job.update event to
  // this Task's session. Queued/running polling remains a liveness fallback
  // for progress produced by older runners — and the only update path at all
  // while the event stream is down.
  const { connected: streamConnected } = useEventStream(token, job?.session_id ?? null, event => {
    if (
      event.type === 'job.update'
      && Number(event.payload?.job_id ?? jobId) === jobId
    ) {
      void load()
    }
  })
  usePolling(load, 1500, {
    enabled: !!job && ['queued', 'running'].includes(job.status),
    immediate: false,
  })

  // On first load of a job, focus the node that matters (the active / review step).
  React.useEffect(() => {
    if (job && seeded.current !== job.id) { seeded.current = job.id; setSel(Math.min(job.current_step_idx, job.steps_state.length - 1)) }
  }, [job])

  const isReview = job?.status === 'review'
  const isMidGate = !!job && isReview && job.current_step_idx < job.steps_state.length - 1
  const reviewStep = job && isReview ? job.steps_state[job.current_step_idx] : null
  React.useEffect(() => { setEdited(reviewStep?.output_summary || '') }, [job?.id, isReview, job?.current_step_idx])

  async function remove() {
    if (busyAction) return
    if (!(await confirmDialog({ title: 'Delete this task?', message: 'The task record and its agent thread are removed. Any designs or files it produced are kept.', confirmLabel: 'Delete', danger: true }))) return
    const seq = ++actionSeq.current
    setBusyAction('delete'); setError('')
    try {
      await deleteJob(token, jobId)
      if (mountedRef.current && seq === actionSeq.current) {
        onChanged?.()
        onBack()
      }
    } catch (e) {
      if (mountedRef.current && seq === actionSeq.current) setError(String(e))
    } finally {
      if (mountedRef.current && seq === actionSeq.current) setBusyAction(null)
    }
  }

  async function approve(body?: { edited_output?: string }) {
    if (busyAction) return
    const seq = ++actionSeq.current
    setBusyAction('approve'); setError('')
    try {
      const u = await approveJob(token, jobId, body)
      if (mountedRef.current && seq === actionSeq.current) {
        setJob(u)
        onChanged?.()
      }
    } catch (e) {
      if (mountedRef.current && seq === actionSeq.current) setError(String(e))
    } finally {
      if (mountedRef.current && seq === actionSeq.current) setBusyAction(null)
    }
  }

  // Chrome Back in the shell owns return-to-origin; no in-page Back control here.
  if (!job) return <div className="job-detail"><div className="task-detail-head"><span className="muted">Task</span></div>{error ? <div className="error-bar">{error}</div> : <p className="muted task-workspace-state">Loading…</p>}</div>

  const projectFromList = projects.find(project => project.slug === job.project_slug)
  const owningProject = owningProjectOverride || projectFromList || (
    job.project_slug
      ? { slug: job.project_slug, name: job.project_name || job.project_slug }
      : null
  )
  const owningContainer = containers.find(container =>
    container.id === job.delegation?.container_id
    || container.slug === job.project_slug)
  const owningAreaLabel = owningAreaLabelOverride || (
    job.delegation
      ? areaDisplayLabel(
          areasByContainer[job.delegation.container_id],
          job.delegation.target_area_id,
        )
      : 'Project default'
  )
  const owningIdentityLabel = owningProject && 'identity_label' in owningProject
    ? owningProject.identity_label
    : null
  const identityLabel = projectIdentityLabel(
    owningContainer || (
      owningIdentityLabel
        ? {
            name: owningProject?.name || 'Project unavailable',
            identity_label: owningIdentityLabel,
          }
        : null
    ),
  )
  const workSelectionDiffers = !!selectedWorkProject
    && selectedWorkProject.slug !== owningProject?.slug
  const ownershipContext = (
    <section className="task-project-context" role="region" aria-label="Task Project">
      <div>
        <span className="eyebrow">Task Project</span>
        <strong>{owningProject?.name || 'Project unavailable'}</strong>
        <small>
          {[identityLabel, `Area: ${owningAreaLabel}`].filter(Boolean).join(' · ')}
        </small>
      </div>
      <div className="task-project-lock">
        <strong>Project locked to this Task</strong>
        {workSelectionDiffers && (
          <small>Work remains {selectedWorkProject.name}</small>
        )}
      </div>
    </section>
  )

  const steps = job.steps_state
  const projectedStatus = projectRun(job).status
  if (!steps.length) return <div className="job-detail">{ownershipContext}<div className="task-detail-head"><strong className="task-title">{job.title}</strong><StatusPill status={projectedStatus} /></div><p className="muted task-workspace-state">This task has no steps.</p></div>
  const cur = steps[Math.min(sel, steps.length - 1)]
  const onReviewStep = isMidGate && sel === job.current_step_idx

  return <div className="job-detail">
    {ownershipContext}
    <div className="task-detail-head">
      <strong className="task-title" title={job.title}>{job.title}</strong>
      <StatusPill status={projectedStatus} />
      <button className="row-action danger jfd-delete" title="Delete task" aria-label="Delete task" onClick={() => void remove()} disabled={!!busyAction}><IconTrash size={15} /></button>
    </div>
    {isReview && job.master_decision
      ? <div className="task-master-decision">
          <MasterDecisionCard
            token={token}
            decision={job.master_decision}
            onChanged={() => {
              void load()
              onChanged?.()
            }}
            onOpenJob={onOpenJob}
            onOpenMaster={onOpenMaster}
          />
        </div>
      : isReview && (isMidGate
      ? <div className="task-review-bar wf-review-mid">
          <span>⏸ Paused for your review — step {job.current_step_idx + 1}{reviewStep ? `: ${reviewStep.name}` : ''}.</span>
          <button className="primary-button" onClick={() => void approve(reviewStep && edited.trim() !== (reviewStep.output_summary || '') ? { edited_output: edited } : undefined)} disabled={!!busyAction}>{busyAction === 'approve' ? 'Approving…' : '✓ Approve & continue'}</button>
        </div>
      : job.worktree
        // Repo job (slice 4): the verdict lives with the changes below — the
        // final approve here is also the local merge, so the two must be one act.
        ? <div className="task-review-bar">
            <span>✅ Ready for review — check the changes below.</span>
          </div>
        : <div className="task-review-bar">
            <span>✅ Ready for review.</span>
            <button className="primary-button" onClick={() => void approve()} disabled={!!busyAction}>{busyAction === 'approve' ? 'Approving…' : '✓ Approve → Done'}</button>
          </div>)}
    {job.status === 'queued' && job.blocked_reason && (
      <div className="task-review-bar" role="status">
        <span>⏳ {job.blocked_reason}</span>
      </div>
    )}
    {['queued', 'running'].includes(job.status)
      && job.session_id != null
      && !streamConnected && (
      <p className="task-connection-hint" role="status">
        Live updates are reconnecting — this page keeps checking in the meantime.
      </p>
    )}
    {error && <div className="error-bar">{error}</div>}
    <SatpamCard token={token} jobId={job.id} interventions={job.satpam} jobStatus={job.status} onChanged={updated => { setJob(updated); onChanged?.() }} />
    {job.worktree && <ChangesReview
      token={token}
      jobId={job.id}
      jobStatus={job.status}
      worktree={job.worktree}
      rejectedReason={job.rejected_reason}
      canDecide={isReview && !isMidGate && !job.master_decision}
      decideBlockedNote={job.master_decision
        ? 'Resolve the Master decision above instead of approving or rejecting here.'
        : undefined}
      onApprove={() => approveJob(token, jobId)}
      onChanged={() => { void load(); onChanged?.() }}
    />}

    <div className="job-flow-wrap">
      {/* Left: the flow diagram — each step a node on a connected spine, colored by state */}
      <div className="job-flow">
        {typeof job.input?.brief === 'string' && job.input.brief && <p className="job-flow-brief" title={job.input.brief}>{job.input.brief}</p>}
        {steps.map((s, i) => <button key={s.id || i} className={`flow-node st-${s.status} ${i === sel ? 'sel' : ''}`} onClick={() => setSel(i)}>
          <span className="flow-dot" />
          <span className="flow-num">{i + 1}</span>
          <span className="flow-name">{s.name}</span>
          {s.review_required && <span className="flow-gate" title="Review gate">⏸</span>}
          <span className="flow-status">{s.status}</span>
        </button>)}
      </div>

      {/* Right: the selected step's detail + output */}
      <div className="job-flow-detail" key={sel}>
        <div className="jfd-head"><span className="wf-step-num">{sel + 1}</span><strong className="jfd-name">{cur.name}</strong><StatusPill status={cur.status} /></div>
        {cur.instruction && <p className="jfd-instr">{cur.instruction}</p>}
        {cur.expected_output && <p className="jfd-expected"><span className="muted">Expected:</span> {cur.expected_output}</p>}
        {onReviewStep
          ? <label className="wf-step-field jfd-edit">Output <span className="muted">(edit before continuing)</span>
              <textarea rows={10} value={edited} onChange={e => setEdited(e.target.value)} placeholder="No output yet." /></label>
          : cur.output_summary
            ? <div className="job-step-output"><MessageContent content={stripQuestionForms(cur.output_summary)} /></div>
            : <p className="muted jfd-empty">{cur.status === 'done' ? 'No output summary.' : cur.status === 'running' ? 'Running…' : cur.error ? cur.error : 'Not started yet.'}</p>}
        {cur.error && cur.output_summary && <p className="error-text">{cur.error}</p>}
        {(() => {
          const list: Artifact[] = cur.produced_artifacts?.length ? cur.produced_artifacts
            : (cur.produced_designs || []).map(d => ({ type: 'design' as const, id: d.id, title: d.title, path: '' }))
          if (!list.length) return null
          const open = (a: Artifact) => {
            if (a.type === 'design' && designStudioEnabled) {
              onOpenDesign?.(a.id || '', job?.project_slug)
              return
            }
            if (!job?.project_slug || !a.path) return
            const path = a.type === 'design'
              ? `${a.path.replace(/\/$/, '')}/scene.json`
              : a.path
            const target = a.target
              ? retargetFile(
                  a.target,
                  a.type === 'design'
                    ? `${a.target.path.replace(/\/$/, '')}/scene.json`
                    : a.target.path,
                )
              : undefined
            onOpenFile?.(job.project_slug, path, target)
          }
          return <div className="jfd-artifacts">
            {list.map(a => <button key={a.path || a.id} className="artifact-chip" onClick={() => open(a)} disabled={a.type === 'design' && !designStudioEnabled && !a.path} title={`Open ${a.title}`}>
              {ART_ICON[a.type] || '📎'} <span>{a.title}</span> <span className="muted">· {a.type === 'design' && designStudioEnabled ? 'open in Design Studio' : 'open'}</span>
            </button>)}
          </div>
        })()}
      </div>
    </div>
  </div>
}
