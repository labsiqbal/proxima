import '@testing-library/jest-dom/vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { ApiError } from '../api/client'
import { deleteProject, discardStaleGuardians } from '../api/projects'
import type { Project } from '../types'
import { ProjectsScreen } from './ProjectsScreen'

vi.mock('../components/projects/OpsMigrationDetail', () => ({
  OpsMigrationDetail: ({ project }: { project: Project }) =>
    <div data-testid="ops-detail">{project.slug}</div>,
}))
vi.mock('../components/projects/RelocateProject', () => ({
  RelocateProjectModal: ({ project }: { project: Project }) =>
    <div data-testid="relocate-modal">{project.slug}</div>,
}))
vi.mock('../api/projects', async importOriginal => {
  const actual = await importOriginal<typeof import('../api/projects')>()
  return {
    ...actual,
    createProject: vi.fn(),
    renameProject: vi.fn(),
    deleteProject: vi.fn(),
    discardStaleGuardians: vi.fn(),
  }
})
vi.mock('../components/ui/Dialog', () => ({
  confirmDialog: vi.fn().mockResolvedValue(true),
  promptDialog: vi.fn().mockResolvedValue(null),
}))
// Every project card now mounts its ICM stages panel; keep those loads local
// and deterministic (an empty, ad-hoc project) for the screen-level tests.
vi.mock('../api/stages', () => ({
  getStages: vi.fn().mockResolvedValue({ stages: [], active: null }),
  createStage: vi.fn(),
  setActiveStage: vi.fn(),
}))

const alpha = {
  slug: 'alpha',
  name: 'Alpha',
  path: '/owner/alpha',
  owner: 'owner',
  visibility: 'private',
  location: { state: 'bound', path: '/owner/alpha', message: '' },
} as Project
const collision = {
  ...alpha,
  slug: 'legacy-collision',
  name: 'Legacy collision',
  path: '/owner/legacy-collision',
} as Project

describe('ProjectsScreen Ops migration routing', () => {
  it('renders the routed project even when another project was active', () => {
    render(<ProjectsScreen
      token="token"
      projects={[alpha, collision]}
      activeProject={alpha}
      opsMigrationSlug={collision.slug}
      onActiveProject={vi.fn()}
      onRefresh={vi.fn().mockResolvedValue(undefined)}
    />)
    expect(screen.getByTestId('ops-detail')).toHaveTextContent('legacy-collision')
  })

  it('surfaces a missing folder as an actionable state, not a broken card', async () => {
    const user = userEvent.setup()
    const moved = {
      ...alpha,
      slug: 'moved',
      name: 'Moved',
      location: {
        state: 'missing',
        path: '/owner/moved',
        message: 'This project’s folder is no longer at its stored location.',
      },
    } as Project
    render(<ProjectsScreen
      token="token"
      projects={[alpha, moved]}
      activeProject={alpha}
      onActiveProject={vi.fn()}
      onRefresh={vi.fn().mockResolvedValue(undefined)}
    />)

    expect(screen.getByText('Folder missing')).toBeInTheDocument()
    expect(screen.getByText(/no longer at its stored location/)).toBeInTheDocument()
    // Only the affected card is flagged.
    expect(screen.getAllByText('Folder missing')).toHaveLength(1)

    await user.click(screen.getByRole('button', { name: 'Find the folder for Moved' }))
    expect(screen.getByTestId('relocate-modal')).toHaveTextContent('moved')
  })

  it('opens migration settings from the matching project card', async () => {
    const open = vi.fn()
    const user = userEvent.setup()
    render(<ProjectsScreen
      token="token"
      projects={[alpha, collision]}
      activeProject={alpha}
      onActiveProject={vi.fn()}
      onOpenOpsMigration={open}
      onRefresh={vi.fn().mockResolvedValue(undefined)}
    />)
    await user.click(screen.getByRole('button', { name: 'Ops migration for Legacy collision' }))
    expect(open).toHaveBeenCalledWith(collision)
  })
})

describe('ProjectsScreen guardian-deadlock recovery (audit G1)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('offers discard + retry when a delete is blocked by proven-dead records', async () => {
    const user = userEvent.setup()
    const blocked = new ApiError(
      409,
      'DELETE /api/projects/alpha failed (409): blocked',
      '/api/projects/alpha',
      'DELETE',
      undefined,
      'blocked',
    )
    blocked.body = {
      code: 'purge_stale_guardians',
      stale_records: [
        { guardian_id: 'e'.repeat(32), record: `1.activity.${'e'.repeat(32)}.guardian.json` },
      ],
    }
    vi.mocked(deleteProject)
      .mockRejectedValueOnce(blocked)
      .mockResolvedValueOnce({ ok: true })
    vi.mocked(discardStaleGuardians).mockResolvedValue({
      discarded: [],
      active_processes: 0,
      unresolved_processes: 0,
    })
    const onRefresh = vi.fn().mockResolvedValue(undefined)
    render(<ProjectsScreen
      token="token"
      projects={[alpha]}
      activeProject={alpha}
      onActiveProject={vi.fn()}
      onRefresh={onRefresh}
    />)

    await user.click(screen.getByRole('button', { name: 'Remove project Alpha' }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('stale process record')

    await user.click(screen.getByRole('button', { name: /Discard stale records/ }))
    await waitFor(() => expect(discardStaleGuardians).toHaveBeenCalledWith('token', 'alpha'))
    await waitFor(() => expect(deleteProject).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(onRefresh).toHaveBeenCalled())
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('keeps a plain delete refusal as a plain error, with no discard offer', async () => {
    const user = userEvent.setup()
    vi.mocked(deleteProject).mockRejectedValueOnce(
      new ApiError(409, 'DELETE failed (409): still running', undefined, undefined, undefined, 'still running'),
    )
    render(<ProjectsScreen
      token="token"
      projects={[alpha]}
      activeProject={alpha}
      onActiveProject={vi.fn()}
      onRefresh={vi.fn().mockResolvedValue(undefined)}
    />)

    await user.click(screen.getByRole('button', { name: 'Remove project Alpha' }))
    expect(await screen.findByText(/still running/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Discard stale records/ })).not.toBeInTheDocument()
    expect(discardStaleGuardians).not.toHaveBeenCalled()
  })
})
