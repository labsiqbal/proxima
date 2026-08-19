import '@testing-library/jest-dom/vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { getGraphJob, updateGraphPlan } from '../api/graph'
import { listTree } from '../api/files'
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
vi.mock('../api/files', async importOriginal => ({
  ...(await importOriginal<typeof import('../api/files')>()),
  listTree: vi.fn(),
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
    <button onClick={() => onMoveNode('script-2', 120, 80)}>Move node</button>
    <button onClick={() => onSelect('script-2')}>Select node</button>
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
    id: 'script-2',
    type: 'script',
    name: 'Run script',
    command: '',
    output_kind: 'text',
  }],
  edges: [],
}

const queuedJob: GraphJob = {
  id: 42,
  session_id: 7,
  title: 'Script plan',
  status: 'queued',
  engine: 'graph',
  graph,
  node_states: [{
    id: 1,
    job_id: 42,
    node_id: 'script-2',
    status: 'pending',
    output_kind: 'text',
    version: 0,
  }],
  project_slug: project.slug,
  plan_approval: 'required',
}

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

describe('GraphScreen script node picker', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    vi.mocked(stateFor).mockReturnValue(undefined)
    vi.mocked(getGraphJob).mockImplementation(async () => structuredClone(queuedJob))
    vi.mocked(updateGraphPlan).mockImplementation(async () => structuredClone(queuedJob))
  })

  it('offers the project scripts library as the only choices', async () => {
    vi.mocked(listTree).mockResolvedValue({
      path: 'scripts',
      entries: [
        { name: 'fetch-data.sh', type: 'file', size: 10 },
        { name: 'nested', type: 'dir', size: 0 },
        { name: 'report.py', type: 'file', size: 20 },
      ],
    })
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Script plan' })

    fireEvent.click(screen.getByRole('button', { name: 'Select node' }))

    const select = await screen.findByRole('combobox', { name: 'Script' })
    await waitFor(() => expect(listTree).toHaveBeenCalledWith('t', 'owner', 'scripts'))
    const options = Array.from(select.querySelectorAll('option')).map(option => option.textContent)
    expect(options).toEqual(['Choose a script…', 'fetch-data.sh', 'report.py'])
  })

  it('tells the owner honestly when the library is empty', async () => {
    vi.mocked(listTree).mockRejectedValue(new Error('no such dir'))
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Script plan' })

    fireEvent.click(screen.getByRole('button', { name: 'Select node' }))

    expect(await screen.findByText(/No saved scripts in this project yet/)).toBeInTheDocument()
  })

  it('opens the inspector on the node a failed save names', async () => {
    vi.mocked(updateGraphPlan).mockRejectedValue(
      new Error("PATCH /api/graph/jobs/42/graph failed (422): script node 'script-2' must name a script in scripts/ as its command"),
    )
    render(<GraphScreen {...props} />)
    await screen.findByRole('heading', { name: 'Script plan' })

    // An edit anywhere queues the autosave; the 422 names script-2.
    fireEvent.click(screen.getByRole('button', { name: 'Move node' }))

    await waitFor(() => expect(updateGraphPlan).toHaveBeenCalled(), { timeout: 2000 })
    // The inspector opened on the offending node: its Script picker is visible.
    expect(await screen.findByRole('combobox', { name: 'Script' })).toBeInTheDocument()
    expect(screen.getByText(/must name a script/)).toBeInTheDocument()
  })
})
