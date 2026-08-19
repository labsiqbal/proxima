import '@testing-library/jest-dom/vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  approveGraphPlan,
  getGraphJob,
  startGraphJob,
  updateGraphPlan,
} from '../api/graph'
import { stateFor } from '../components/workflows/GraphCanvas'
import type { GraphJob, WorkflowGraph } from '../types'
import { GraphScreen } from './GraphScreen'

vi.mock('../api/graph', () => ({
  listGraphJobs: vi.fn().mockResolvedValue({ items: [] }),
  listGraphTemplates: vi.fn().mockResolvedValue({ items: [] }),
  getGraphJob: vi.fn(),
  createGraphJob: vi.fn(),
  deleteGraphJob: vi.fn(),
  deleteGraphTemplate: vi.fn(),
  setGraphTemplateStatus: vi.fn(),
  saveGraphTemplate: vi.fn(),
  startGraphJob: vi.fn(),
  updateGraphPlan: vi.fn(),
  answerGraphNode: vi.fn(),
  approveGraphJob: vi.fn(),
  approveGraphNode: vi.fn(),
  approveGraphNodeScript: vi.fn(),
  approveGraphPlan: vi.fn(),
  editGraphNodeOutput: vi.fn(),
  rerunGraphNode: vi.fn(),
}))
vi.mock('../api/schedules', () => ({
  listSchedules: vi.fn().mockResolvedValue([]),
}))
vi.mock('../api/runs', () => ({
  activeRuns: vi.fn().mockResolvedValue({ session_ids: [] }),
}))
vi.mock('../api/jobs', () => ({ getJobDiff: vi.fn() }))
vi.mock('../api/profiles', () => ({
  runnerCapabilities: vi.fn().mockResolvedValue({ skills: [], mcp: [] }),
}))
vi.mock('../api/projects', () => ({
  listProjectAreas: vi.fn().mockResolvedValue({ code_areas: [], ops_area: null }),
}))
vi.mock('../hooks/useProjectMentionItems', () => ({
  useProjectMentionItems: () => [],
}))
vi.mock('../components/workflows/GraphCanvas', () => ({
  GraphCanvas: ({ onMoveNode, onSelect }: {
    onMoveNode: (nodeId: string, x: number, y: number) => void
    onSelect: (nodeId: string) => void
  }) => <>
    <button onClick={() => onMoveNode('step', 120, 80)}>Move node</button>
    <button onClick={() => onSelect('step')}>Select node</button>
  </>,
  stateFor: vi.fn(() => undefined),
  statusLabel: (status: string) => status,
}))

const project = {
  slug: 'owner',
  name: 'owner',
  path: '/tmp/owner',
  owner: 'owner',
  visibility: 'private' as const,
}

const graph: WorkflowGraph = {
  nodes: [{
    id: 'step',
    type: 'agent',
    name: 'Draft',
    instruction: 'Write',
    output_kind: 'text',
  }],
  edges: [],
}

const queuedJob: GraphJob = {
  id: 42,
  session_id: 7,
  title: 'Untitled plan',
  status: 'queued',
  engine: 'graph',
  graph,
  node_states: [{
    id: 1,
    job_id: 42,
    node_id: 'step',
    status: 'pending',
    output_kind: 'text',
    version: 0,
  }],
  project_slug: project.slug,
  plan_approval: 'required',
  spec_markdown: '## Goal\n\nBuild the thing.',
}

// The server truth the GET/poll mock serves; mutations (PATCH, approve) update it
// the way the real backend would, so re-reads see their effect.
let currentJob: GraphJob

const props = {
  token: 't',
  projects: [project],
  activeProject: project,
  onActiveProject: vi.fn(),
  profiles: [],
  profileId: null as number | null,
  activeProfile: null,
  pendingJobId: queuedJob.id,
}

describe('GraphScreen plan approval + spec panel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(stateFor).mockReturnValue(undefined)
    currentJob = structuredClone(queuedJob)
    vi.mocked(getGraphJob).mockImplementation(async () => structuredClone(currentJob))
    vi.mocked(updateGraphPlan).mockImplementation(async (_token, _jobId, body) => {
      if (body.title !== undefined) currentJob = { ...currentJob, title: body.title }
      if (body.graph) currentJob = { ...currentJob, graph: structuredClone(body.graph) }
      if (body.spec_markdown !== undefined) currentJob = { ...currentJob, spec_markdown: body.spec_markdown }
      return structuredClone(currentJob)
    })
    vi.mocked(approveGraphPlan).mockImplementation(async () => {
      currentJob = { ...currentJob, plan_approved_at: '2026-08-18T10:00:00Z' }
      return { ok: true }
    })
    vi.mocked(startGraphJob).mockResolvedValue({
      ...structuredClone(currentJob),
      status: 'running',
    })
  })

  it('requires approval before Run, then approves and unlocks Run', async () => {
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })

    const run = screen.getByRole('button', { name: '▶ Run' })
    expect(run).toBeDisabled()
    expect(run).toHaveAttribute('title', 'Approve the plan before running')

    fireEvent.click(screen.getByRole('button', { name: 'Approve plan' }))

    await waitFor(() => expect(approveGraphPlan).toHaveBeenCalledWith('t', 42))
    expect(await screen.findByText('Approved')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Approve plan' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '▶ Run' })).toBeEnabled()
  })

  it('flips to re-approve after a local edit and blocks Run again', async () => {
    currentJob = { ...currentJob, plan_approved_at: '2026-08-18T10:00:00Z' }
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })
    expect(await screen.findByText('Approved')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Move node' }))

    expect(await screen.findByText('Changes since approval — re-approve')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Approve plan' })).toBeInTheDocument()
    const run = screen.getByRole('button', { name: '▶ Run' })
    expect(run).toBeDisabled()
    expect(run).toHaveAttribute('title', 'The plan changed since approval — re-approve before running')

    // The pill stays stale after the edit autosaves: the approval binds to what
    // was approved, not to whatever the plan later became.
    await waitFor(() => expect(updateGraphPlan).toHaveBeenCalled(), { timeout: 2000 })
    await waitFor(() => expect(screen.getByText('Saved ✓')).toBeInTheDocument())
    expect(screen.getByText('Changes since approval — re-approve')).toBeInTheDocument()
  })

  it('shows no approval UI for exempt plans and leaves Run free', async () => {
    currentJob = { ...currentJob, plan_approval: 'exempt' }
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })

    expect(screen.queryByRole('button', { name: 'Approve plan' })).not.toBeInTheDocument()
    expect(screen.queryByText('Approved')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '▶ Run' })).toBeEnabled()
  })

  it('renders the spec as markdown and autosaves edits through the plan PATCH', async () => {
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })

    expect(screen.getByRole('heading', { name: 'Goal' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Plan spec' }), {
      target: { value: '## Goal\n\nBuild the other thing.' },
    })

    await waitFor(() => expect(updateGraphPlan).toHaveBeenCalledWith('t', 42, {
      title: 'Untitled plan',
      spec_markdown: '## Goal\n\nBuild the other thing.',
    }), { timeout: 2000 })
  })

  it('hides the spec panel when the plan has no spec', async () => {
    currentJob = { ...currentJob, spec_markdown: null, plan_approval: 'exempt' }
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })

    expect(screen.queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: 'Plan spec' })).not.toBeInTheDocument()
  })

  it('shows acceptance and spec_ref under the node instruction', async () => {
    currentJob = {
      ...currentJob,
      graph: {
        nodes: [{
          ...graph.nodes[0],
          acceptance: 'The report exists and cites sources.',
          spec_ref: 'Goal › ticket 1',
        }],
        edges: [],
      },
    }
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })

    fireEvent.click(screen.getByRole('button', { name: 'Select node' }))

    expect(await screen.findByText('Acceptance')).toBeInTheDocument()
    expect(screen.getByText('The report exists and cites sources.')).toBeInTheDocument()
    expect(screen.getByText('Spec reference')).toBeInTheDocument()
    expect(screen.getByText('Goal › ticket 1')).toBeInTheDocument()
  })

  it('surfaces a start 409 refusal in the Run dialog', async () => {
    currentJob = { ...currentJob, plan_approved_at: '2026-08-18T10:00:00Z' }
    vi.mocked(startGraphJob).mockRejectedValue(
      new Error('POST /api/graph/jobs/42/start failed (409): plan_approval_stale'),
    )
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Untitled plan' })
    expect(await screen.findByText('Approved')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: '▶ Run' }))
    expect(await screen.findByRole('dialog', { name: 'Run Untitled plan' })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Run workflow' }))

    expect(await screen.findByRole('alert')).toHaveTextContent(/plan_approval_stale/)
  })
})
