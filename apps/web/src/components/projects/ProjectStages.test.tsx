import '@testing-library/jest-dom/vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { createStage, getStages, setActiveStage } from '../../api/stages'
import type { IcmStage, IcmStagesState } from '../../api/stages'
import type { Project } from '../../types'
import { ProjectStages } from './ProjectStages'

vi.mock('../../api/stages', () => ({
  getStages: vi.fn(),
  createStage: vi.fn(),
  setActiveStage: vi.fn(),
}))

const project = {
  slug: 'alpha',
  name: 'Alpha',
  path: '/owner/alpha',
  owner: 'owner',
  visibility: 'private',
  location: { state: 'bound', path: '/owner/alpha', message: '' },
} as Project

const research: IcmStage = { slug: '01_research', nn: '01', name: 'Research', has_contract: true, has_output: false }
const draft: IcmStage = { slug: '02_draft', nn: '02', name: 'Draft', has_contract: false, has_output: false }

const stagesState = (stages: IcmStage[], active: string | null): IcmStagesState => ({ stages, active })

describe('ProjectStages (ICM stage contracts, model 3)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('renders the stage list with the active stage marked', async () => {
    vi.mocked(getStages).mockResolvedValue(stagesState([research, draft], research.slug))
    render(<ProjectStages token="token" project={project} />)

    expect(await screen.findByText('Research')).toBeInTheDocument()
    expect(screen.getByText('Draft')).toBeInTheDocument()
    expect(screen.getByText('01')).toBeInTheDocument()
    expect(screen.getByText('02')).toBeInTheDocument()
    // The active stage carries the pill; only the stage with a CONTEXT.md on
    // disk carries the contract marker.
    expect(screen.getByText('Active')).toBeInTheDocument()
    expect(screen.getByText('contract')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Unset active stage Research' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Set active stage Draft' })).toBeInTheDocument()
  })

  it('set active calls PUT and re-renders from the returned state', async () => {
    const user = userEvent.setup()
    vi.mocked(getStages).mockResolvedValue(stagesState([research, draft], research.slug))
    vi.mocked(setActiveStage).mockResolvedValue(stagesState([research, draft], draft.slug))
    render(<ProjectStages token="token" project={project} />)

    await user.click(await screen.findByRole('button', { name: 'Set active stage Draft' }))
    await waitFor(() => expect(setActiveStage).toHaveBeenCalledWith('token', 'alpha', draft.slug))

    expect(await screen.findByRole('button', { name: 'Unset active stage Draft' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Set active stage Research' })).toBeInTheDocument()
  })

  it('unset active sends null and returns the project to ad-hoc', async () => {
    const user = userEvent.setup()
    vi.mocked(getStages).mockResolvedValue(stagesState([research, draft], research.slug))
    vi.mocked(setActiveStage).mockResolvedValue(stagesState([research, draft], null))
    render(<ProjectStages token="token" project={project} />)

    await user.click(await screen.findByRole('button', { name: 'Unset active stage Research' }))
    await waitFor(() => expect(setActiveStage).toHaveBeenCalledWith('token', 'alpha', null))

    await waitFor(() => expect(screen.queryByText('Active')).not.toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Set active stage Research' })).toBeInTheDocument()
  })

  it('new stage scaffolds by name and appends the returned row', async () => {
    const user = userEvent.setup()
    vi.mocked(getStages).mockResolvedValue(stagesState([research], null))
    vi.mocked(createStage).mockResolvedValue(stagesState([research, draft], null))
    render(<ProjectStages token="token" project={project} />)

    await user.type(await screen.findByLabelText('New stage name'), 'Draft')
    await user.click(screen.getByRole('button', { name: 'New stage' }))
    await waitFor(() => expect(createStage).toHaveBeenCalledWith('token', 'alpha', 'Draft'))

    expect(await screen.findByText('Draft')).toBeInTheDocument()
    expect(screen.getByLabelText('New stage name')).toHaveValue('')
  })

  it('says the honest ad-hoc line when the project has no stages', async () => {
    vi.mocked(getStages).mockResolvedValue(stagesState([], null))
    render(<ProjectStages token="token" project={project} />)

    expect(await screen.findByText(
      'No stages yet — work runs ad-hoc. Add one when the flow is designed.',
    )).toBeInTheDocument()
    // The scaffold form stays available - the empty state is not a dead end.
    expect(screen.getByLabelText('New stage name')).toBeInTheDocument()
  })

  it('a failed load shows the reason and offers nothing to click', async () => {
    vi.mocked(getStages).mockRejectedValue(new Error('server unreachable'))
    render(<ProjectStages token="token" project={project} />)

    expect(await screen.findByRole('alert')).toHaveTextContent(/Could not load stages: server unreachable/)
    expect(screen.queryByLabelText('New stage name')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Set active/ })).not.toBeInTheDocument()
  })
})
