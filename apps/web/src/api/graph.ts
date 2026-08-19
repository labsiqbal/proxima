import { api } from './client'
import type { GraphJob, GraphTemplate, WorkflowGraph, WorkflowInput } from '../types'

export type GraphJobCreate = {
  title: string
  graph: WorkflowGraph
  input?: Record<string, unknown>
  project_id?: number | null
  project_slug?: string | null
  profile_id?: number | null
  workflow_id?: number | null
}

export const createGraphJob = (token: string, body: GraphJobCreate) =>
  api<GraphJob>('/api/graph/jobs', token, { method: 'POST', body: JSON.stringify(body) })

export const listGraphJobs = (token: string, projectSlug?: string | null) => {
  const query = projectSlug ? `?project_slug=${encodeURIComponent(projectSlug)}` : ''
  return api<{ items: GraphJob[] }>(`/api/graph/jobs${query}`, token)
}

export const listGraphTemplates = (token: string, projectSlug?: string | null, includeArchived = false) => {
  const query = new URLSearchParams()
  if (projectSlug) query.set('project_slug', projectSlug)
  if (includeArchived) query.set('include_archived', 'true')
  const suffix = query.size ? `?${query}` : ''
  return api<{ items: GraphTemplate[] }>(`/api/graph/templates${suffix}`, token)
}

export const getGraphJob = (token: string, jobId: number) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}`, token)

/** The plan's pinned chat thread, re-created server-side if it was deleted (#150). */
export const ensureGraphJobChat = (token: string, jobId: number) =>
  api<{ session_id: number; created: boolean }>(
    `/api/graph/jobs/${jobId}/chat`, token, { method: 'POST' },
  )

export const updateGraphPlan = (
  token: string,
  jobId: number,
  body: { graph?: WorkflowGraph; title?: string; spec_markdown?: string },
) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/graph`, token, {
    method: 'PATCH',
    body: JSON.stringify(body),
  })

// Plan-approval gate (model 2): approves the exact graph+spec the owner sees —
// the server binds the approval to their hash, so any later edit makes start
// refuse 409 plan_approval_stale until re-approved.
export const approveGraphPlan = (token: string, jobId: number) =>
  api<{ ok: boolean }>(`/api/graph/jobs/${jobId}/approve-plan`, token, { method: 'POST' })

export const startGraphJob = (
  token: string,
  jobId: number,
  input?: Record<string, string>,
) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/start`, token, {
    method: 'POST',
    body: JSON.stringify(input === undefined ? {} : { input }),
  })

export const editGraphNodeOutput = (token: string, jobId: number, nodeId: string, value: unknown) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/nodes/${encodeURIComponent(nodeId)}/output`, token, {
    method: 'PATCH',
    body: JSON.stringify({ value }),
  })

export const rerunGraphNode = (token: string, jobId: number, nodeId: string) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/nodes/${encodeURIComponent(nodeId)}/rerun`, token, { method: 'POST' })

export const approveGraphNode = (token: string, jobId: number, nodeId: string) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/nodes/${encodeURIComponent(nodeId)}/approve`, token, { method: 'POST' })

// Decision-hold (slice 12): answer a parked node's DECISION_NEEDED question.
// Works while the plan is running - independent branches never waited.
export const answerGraphNode = (token: string, jobId: number, nodeId: string, answer: string) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/nodes/${encodeURIComponent(nodeId)}/answer`, token, {
    method: 'POST',
    body: JSON.stringify({ answer }),
  })

// What the approval card renders (audit F4): the script's current bytes and
// their sha256, read together server-side, so the owner reviews actual content.
export type GraphNodeScript = {
  script: string
  sha256: string
  content: string
  truncated: boolean
  trusted_sha256: string | null
}

export const getGraphNodeScript = (token: string, jobId: number, nodeId: string) =>
  api<GraphNodeScript>(`/api/graph/jobs/${jobId}/nodes/${encodeURIComponent(nodeId)}/script`, token)

// The one-time, hash-bound script approval (T6): trusts the script's CURRENT
// content and reruns the blocked step. Unchanged scripts never ask again.
// expectedSha256 is the hash the owner reviewed — the server refuses (409)
// if the file on disk changed since it was shown (audit F4).
export const approveGraphNodeScript = (token: string, jobId: number, nodeId: string, expectedSha256: string) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/nodes/${encodeURIComponent(nodeId)}/approve-script`, token, {
    method: 'POST',
    body: JSON.stringify({ expected_sha256: expectedSha256 }),
  })

export const approveGraphJob = (token: string, jobId: number) =>
  api<GraphJob>(`/api/graph/jobs/${jobId}/approve`, token, { method: 'POST' })

export const saveGraphTemplate = (
  token: string,
  jobId: number,
  body: { name?: string; description?: string; category?: string; inputs?: WorkflowInput[] },
) => api<GraphTemplate>(`/api/graph/jobs/${jobId}/save-template`, token, {
  method: 'POST',
  body: JSON.stringify(body),
})

// Deleting a plan is deleting its job row: node states cascade, and every session the
// job owns (the main thread plus one per executed node) is swept server-side.
export const deleteGraphJob = (token: string, jobId: number) =>
  api<{ ok: boolean }>(`/api/jobs/${jobId}`, token, { method: 'DELETE' })

// A template is a workflows row; the shared delete takes either engine. Schedules
// referencing it go with it — a schedule for a deleted workflow could never run.
export const deleteGraphTemplate = (token: string, templateId: number) =>
  api<{ ok: boolean }>(`/api/workflows/${templateId}`, token, { method: 'DELETE' })

// Lifecycle only: pausing (draft) takes a template out of the scheduler's rotation —
// it fires none but 'active' — and resuming puts it back. Authoring stays on the canvas.
export const setGraphTemplateStatus = (token: string, templateId: number, status: 'active' | 'draft' | 'archived') =>
  api<GraphTemplate>(`/api/workflows/${templateId}`, token, { method: 'PATCH', body: JSON.stringify({ status }) })
