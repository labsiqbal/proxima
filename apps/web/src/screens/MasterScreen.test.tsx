import '@testing-library/jest-dom/vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { MasterScreen, formatBudget, resolveMasterProjectSlug } from './MasterScreen'
import { useMasterState } from '../master/MasterStateProvider'
import { getCommandCatalog } from '../api/commands'
import { listArtifacts, listReferenceFiles } from '../api/files'

vi.mock('../master/MasterStateProvider', async importOriginal => ({
  ...(await importOriginal<typeof import('../master/MasterStateProvider')>()),
  useMasterState: vi.fn(),
}))
vi.mock('../api/commands', () => ({ getCommandCatalog: vi.fn() }))
vi.mock('../api/files', () => ({
  listReferenceFiles: vi.fn(),
  listArtifacts: vi.fn(),
  uploadFile: vi.fn(),
}))

const actions = {
  setDraft: vi.fn(),
  setSelection: vi.fn(),
  seedDraft: vi.fn(),
  send: vi.fn().mockResolvedValue(undefined),
  setHomeActive: vi.fn(),
  markRead: vi.fn(),
  setScrollState: vi.fn(),
  setFocus: vi.fn().mockResolvedValue(undefined),
  setHistory: vi.fn(),
  setTargetContainer: vi.fn(),
  setTargetArea: vi.fn(),
  loadTargetAreas: vi.fn().mockResolvedValue(undefined),
  openPopup: vi.fn(),
  closePopup: vi.fn(),
  togglePopup: vi.fn(),
  setPopupCorner: vi.fn(),
  dismissToast: vi.fn(),
  refresh: vi.fn().mockResolvedValue(undefined),
  updateSettings: vi.fn().mockResolvedValue(undefined),
  clearError: vi.fn(),
}

const state = {
  enabled: true,
  loading: false,
  desk: {
    session: { id: 9, title: 'Master', mode: 'master' },
    master_run: null,
    backing_runner: 'codex',
    jobs: [
      { id: 1, title: 'Queued Task', desk_status: 'queued', status: 'queued', project_name: 'Acme' },
      { id: 2, title: 'Running Task', desk_status: 'running', status: 'running', project_name: 'Acme' },
      { id: 3, title: 'Review Task', desk_status: 'review', status: 'review', project_name: 'Acme' },
      { id: 4, title: 'Completed Task', desk_status: 'done', status: 'done', project_name: 'Acme' },
      { id: 5, title: 'Failed Task', desk_status: 'failed', status: 'failed', project_name: 'Acme' },
      { id: 6, title: 'Cancelled Task', desk_status: 'cancelled', status: 'cancelled', project_name: 'Acme' },
    ],
    unattended: false,
    budgets: {
      unattended: false,
      budget_turns: 20,
      budget_wall_seconds: 14400,
      budget_tokens: null,
      tour_core_done: true,
    },
    capacity: { running: 1, max: 3, free: 2, queued: 1 },
    attention: [],
    checkpoints: [],
  },
  messages: [],
  activeRun: null,
  connection: {
    state: 'connected',
    resumeCursor: 12,
    reconnectCount: 0,
    error: '',
  },
  unread: { count: 0 },
  composer: {
    draft: '',
    selection: { start: 0, end: 0 },
    sending: false,
    error: '',
    focusRequest: 0,
  },
  view: {
    homeActive: true,
    scrollTop: 0,
    followTail: true,
    anchorMessageId: null,
  },
  focus: { mode: 'fleet', containerId: null },
  target: { mode: 'auto', containerId: null, areaId: null },
  popup: { open: false, preferredCorner: 'right' },
  toasts: [],
  fleet: {
    loading: false,
    error: '',
    containers: [],
    areasByContainer: {},
  },
  actions,
}

const runners = [{
  id: 'codex',
  displayName: 'Codex',
  installed: true,
  runnable: true,
  masterChatOnly: true,
  masterEligible: true,
  masterUnavailableReason: null,
}]

describe('resolveMasterProjectSlug', () => {
  it('uses shell Container only for attachments, then an active Task Container', () => {
    expect(resolveMasterProjectSlug({ slug: 'shell' } as never, [{ desk_status: 'running', project_slug: 'task' }])).toBe('shell')
    expect(resolveMasterProjectSlug(null, [{ desk_status: 'queued', project_slug: 'task' }])).toBe('task')
    expect(resolveMasterProjectSlug(null, [{ desk_status: 'done', project_slug: 'old' }])).toBeUndefined()
  })
})

describe('MasterScreen', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(useMasterState).mockReturnValue(state as never)
    vi.mocked(getCommandCatalog).mockReturnValue(new Promise(() => {}))
    vi.mocked(listReferenceFiles).mockReturnValue(new Promise(() => {}))
    vi.mocked(listArtifacts).mockReturnValue(new Promise(() => {}))
  })

  it('renders the full Master home, one composer, connection, and every Task state', () => {
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    expect(screen.getByRole('heading', { level: 1, name: 'Master' })).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('Live')
    expect(screen.getAllByRole('textbox', { name: 'Message Master' })).toHaveLength(1)
    expect(screen.getByText('Queued Task')).toBeInTheDocument()
    expect(screen.getByText('Running Task')).toBeInTheDocument()
    expect(screen.getByText('Review Task')).toBeInTheDocument()
    expect(screen.getByText('Completed Task')).toBeInTheDocument()
    expect(screen.getByText('Failed Task')).toBeInTheDocument()
    expect(screen.getByText('Cancelled Task')).toBeInTheDocument()
    expect(screen.getByLabelText('Task status summary')).toHaveTextContent('Queued')
    expect(screen.getByLabelText('Master work panel')).toBeInTheDocument()
  })

  it('offers only dynamically eligible runners for Master', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      desk: { ...state.desk, backing_runner: 'claude-code' },
    } as never)
    render(
      <MasterScreen
        token="token"
        runners={[
          {
            id: 'claude-code',
            displayName: 'Claude Code',
            installed: true,
            runnable: true,
            masterChatOnly: false,
            masterEligible: false,
            masterUnavailableReason: 'adapter does not prove the chat-only boundary',
          },
          ...runners,
          {
            id: 'grok',
            displayName: 'Grok',
            installed: true,
            runnable: true,
            masterChatOnly: false,
            masterEligible: false,
            masterUnavailableReason: 'adapter does not prove the chat-only boundary',
          },
        ] as never}
        onOpenJob={vi.fn()}
      />,
    )

    expect(screen.getByRole('option', {
      name: 'Claude Code (adapter does not prove the chat-only boundary)',
    }))
      .toBeDisabled()
    expect(screen.getByRole('option', { name: 'Codex' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'Grok' })).not.toBeInTheDocument()
  })

  it('disables a declared adapter when host conformance fails', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      desk: { ...state.desk, backing_runner: 'codex' },
    } as never)
    render(
      <MasterScreen
        token="token"
        runners={[{
          id: 'codex',
          displayName: 'Codex',
          installed: true,
          runnable: true,
          masterChatOnly: true,
          masterEligible: false,
          masterUnavailableReason: 'Codex 0.144.9 is below required 0.145.0',
        }] as never}
        onOpenJob={vi.fn()}
      />,
    )

    expect(screen.getByRole('option', {
      name: 'Codex (Codex 0.144.9 is below required 0.145.0)',
    })).toBeDisabled()
    expect(screen.queryByRole('option', { name: 'Codex' })).not.toBeInTheDocument()
  })

  it('does not mount a hidden home composer on another shell surface', () => {
    render(
      <MasterScreen
        token="token"
        runners={runners as never}
        onOpenJob={vi.fn()}
        active={false}
      />,
    )
    expect(screen.queryByRole('textbox', { name: 'Message Master' }))
      .not.toBeInTheDocument()
    expect(actions.setHomeActive).toHaveBeenCalledWith(false)
  })

  it('routes the compact draft-a-task affordance through the provider-owned draft', async () => {
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    await userEvent.setup().click(screen.getByRole('button', { name: 'Draft a task delegation' }))
    expect(actions.seedDraft).toHaveBeenCalledWith('Delegate a new Task: ')
  })

  it('keeps Focus independent from the shell Container and defaults to Master routing', async () => {
    render(
      <MasterScreen
        token="token"
        runners={runners as never}
        activeProject={{ slug: 'shell-container' } as never}
        onOpenJob={vi.fn()}
      />,
    )
    expect(screen.getByRole('combobox', { name: 'Master Focus' })).toHaveValue('')
    expect(screen.getByRole('combobox', { name: 'Master message target' }))
      .toHaveValue('')
    expect(screen.getByRole('option', { name: 'Let Master route' }))
      .toBeInTheDocument()
    expect(actions.setFocus).not.toHaveBeenCalled()
  })

  it('only bridges the shell Container into Master after an explicit request', async () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      fleet: {
        loading: false,
        error: '',
        containers: [{ id: 21, slug: 'shell-container', name: 'Shell', identity_label: 'Shell' }],
        areasByContainer: {},
      },
    } as never)
    render(
      <MasterScreen
        token="token"
        runners={runners as never}
        activeProject={{ slug: 'shell-container' } as never}
        onOpenJob={vi.fn()}
      />,
    )
    expect(actions.setFocus).not.toHaveBeenCalled()
    await userEvent.setup().click(screen.getByRole('button', { name: 'Focus Master here' }))
    expect(actions.setFocus).toHaveBeenCalledWith(21)
    expect(actions.setHistory).toHaveBeenCalledWith({ kind: 'container', containerId: 21 })
  })

  it('shows explicit Container metadata, an advanced Area override, and the Focus warning', async () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      focus: { mode: 'fleet', containerId: null },
      target: { mode: 'explicit', containerId: 21, areaId: null },
      fleet: {
        loading: false,
        error: '',
        containers: [{
          id: 21,
          slug: 'acme',
          name: 'Beacon release',
          identity_label: 'General',
        }, {
          id: 22,
          slug: 'atlas',
          name: 'Atlas private ops',
          identity_label: 'General',
        }],
        areasByContainer: {
          21: {
            container_id: 21,
            container_slug: 'acme',
            ops_area: { id: 210, kind: 'ops', rel_path: '.proxima/ops' },
            code_areas: [{ id: 211, kind: 'code', rel_path: '.' }],
          },
        },
      },
    } as never)
    const user = userEvent.setup()
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)

    const warning = document.querySelector('.master-target-warning')
    expect(warning).not.toBeNull()
    expect(warning).toHaveTextContent('Identity: General')
    expect(warning).toHaveTextContent('Area: Master chooses')
    expect(screen.getAllByRole('option', { name: 'Beacon release (General)' }).length)
      .toBeGreaterThan(0)
    expect(screen.getAllByRole('option', { name: 'Atlas private ops (General)' }).length)
      .toBeGreaterThan(0)
    await user.click(screen.getByText('Area override (advanced)'))
    expect(screen.getByRole('combobox', { name: 'Target Area override' }))
      .toHaveAccessibleName('Target Area override')
    expect(screen.getByRole('option', { name: 'Master chooses Area' }))
      .toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'Operations' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'Code: repository root' }))
      .toBeInTheDocument()
  })

  it('keeps deleted Container history selectable by immutable attribution', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      messages: [{
        id: 90,
        role: 'assistant',
        content: 'Historical result',
        message_focus: {
          focus_epoch_id: 9,
          focus_container_id: 44,
          subject_container_id: null,
        },
      }],
    } as never)

    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)

    expect(screen.getByRole('option', { name: 'Unavailable Project #44' }))
      .toBeInTheDocument()
  })

  it('keeps unique Project, identity, and Area in sent message metadata', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      historyMessages: [{
        id: 94,
        role: 'user',
        content: 'Ship the release',
        master_target: {
          focus_mode: 'fleet',
          focus_container_id: null,
          target_mode: 'explicit',
          target_container_id: 21,
          target_area_id: 211,
        },
      }],
      fleet: {
        loading: false,
        error: '',
        containers: [{
          id: 21,
          slug: 'beacon',
          name: 'Beacon release',
          identity_label: 'General',
        }],
        areasByContainer: {
          21: {
            container_id: 21,
            container_slug: 'beacon',
            ops_area: { id: 210, kind: 'ops', rel_path: '.proxima/ops' },
            code_areas: [{ id: 211, kind: 'code', rel_path: '.' }],
          },
        },
      },
    } as never)

    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)

    const metadata = document.querySelector('.master-message-target')
    expect(metadata).toHaveTextContent('Beacon release')
    expect(metadata).toHaveTextContent('Identity: General')
    expect(metadata).toHaveTextContent('Area: Code: repository root')
  })

  it('keeps successful tool activity compact until its audit details are requested', async () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      history: { kind: 'container', containerId: 21 },
      historyMessages: [{
        id: 91,
        role: 'system',
        content: 'Master tool results:\n```json\n[{"ok":true,"tool":"list_tasks","result":{"jobs":[]}}]\n```',
        historyKind: 'focused-segment',
      }],
    } as never)

    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)

    const disclosure = document.querySelector('.master-tool-results') as HTMLDetailsElement
    expect(disclosure).not.toBeNull()
    expect(disclosure.open).toBe(false)
    expect(disclosure.closest('article')).toHaveTextContent('Focused segment')
    expect(disclosure.querySelector('summary')).toHaveTextContent('Work queue checked')

    await userEvent.setup().click(disclosure.querySelector('summary') as HTMLElement)
    expect(disclosure.open).toBe(true)
    expect(screen.getByRole('group', { name: 'Master tool results' })).toBeInTheDocument()
  })

  it('summarizes failed and streaming tool results without expanding raw payloads', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      historyMessages: [
        {
          id: 92,
          role: 'system',
          content: 'Master tool results:\n```json\n[{"ok":false,"tool":"delegate_tasks","error":{"message":"Task capacity is full"}}]\n```',
        },
        {
          id: 93,
          role: 'system',
          content: 'Master tool results:\n```json\n[{"ok":true,"tool":"delegate_tasks"',
        },
      ],
    } as never)

    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)

    const disclosures = document.querySelectorAll<HTMLDetailsElement>('.master-tool-results')
    expect(disclosures).toHaveLength(2)
    expect([...disclosures].every(disclosure => !disclosure.open)).toBe(true)
    expect(disclosures[0].querySelector('summary')).toHaveTextContent('Product action could not run')
    expect(disclosures[1].querySelector('summary')).toHaveTextContent('Master is updating a tool result')
    expect(disclosures[1].querySelector('.master-tool-unreadable'))
      .toHaveTextContent('Master is still receiving this tool result. Technical detail is available below.')
  })

  it('disables the only composer while Master is working', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      activeRun: { id: 3, status: 'running' },
      desk: { ...state.desk, master_run: { id: 3, status: 'running' } },
    } as never)
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    expect(screen.getByRole('textbox', { name: 'Message Master' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Master is working' })).toBeDisabled()
  })

  it('keeps the shared conversation and composer flat while the work panel uses cards', () => {
    const css = readFileSync(resolve(__dirname, '../styles.css'), 'utf8')
    const conversationBlock = css.match(/\.master-conversation\s*\{[^}]+\}/)
    expect(conversationBlock?.[0]).toMatch(/border:\s*0/)
    expect(conversationBlock?.[0]).toMatch(/background:\s*transparent/)
    const sideBlock = css.match(/\.master-side-section\s*\{[^}]+\}/)
    expect(sideBlock?.[0]).toMatch(/border:\s*1px solid/)
    expect(sideBlock?.[0]).toMatch(/border-radius:\s*var\(--radius-lg\)/)
  })

  it('reads as a chat: history, target picker and composer share one anchored column', () => {
    const css = readFileSync(resolve(__dirname, '../styles.css'), 'utf8')
    // The thread is the desk's scrollport and carries one centered column...
    const threadBlock = css.match(/\.master-thread\s*\{[^}]+\}/)
    expect(threadBlock?.[0]).toMatch(/overflow-y:\s*auto/)
    expect(threadBlock?.[0]).toMatch(
      /grid-template-columns:\s*min\(100%,\s*var\(--master-chat-column-width\)\)/,
    )
    // ...and the composer is anchored below it on that same measure, never
    // scrolling away with the history (#152).
    const dockBlock = css.match(/\.master-composer-dock\s*\{[^}]+\}/)
    expect(dockBlock?.[0]).toMatch(/flex:\s*0 0 auto/)
    expect(css).toMatch(
      /\.master-composer-dock > \*\s*\{[^}]*width:\s*min\(100%,\s*var\(--master-chat-column-width\)\)/,
    )
  })

  it('gives every rail card one anatomy: eyebrow, title, aligned count and chevron', () => {
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    const heads = document.querySelectorAll('.master-section-head')
    expect(heads).toHaveLength(3)
    for (const head of heads) {
      const shape = [...head.children].map(child => child.className || child.tagName)
      expect(shape).toEqual([
        'eyebrow',
        'STRONG',
        'master-count',
        'master-section-chevron',
      ])
    }
  })

  it('states an empty rail card in one quiet line', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      desk: {
        ...state.desk,
        jobs: [],
        decisions: [],
        attention: [],
        checkpoints: [],
      },
    } as never)
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    const zeros = document.querySelectorAll('.master-zero')
    expect(zeros).toHaveLength(3)
    for (const zero of zeros) {
      expect(zero.tagName).toBe('P')
      expect(zero.childElementCount).toBe(0)
    }
  })

  it('keeps every Delegate information panel available without a hide control', () => {
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    expect(screen.getByText('Master Tasks')).toBeInTheDocument()
    expect(screen.getByText('Needs your attention')).toBeInTheDocument()
    expect(screen.getByText('Checkpoints')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /work panel/i })).not.toBeInTheDocument()
  })

  it('focuses the durable origin message once after Master mounts', async () => {
    const onFocusMessageConsumed = vi.fn()
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      messages: [
        {
          id: 21,
          role: 'user',
          content: 'Need a rollout window',
          author: 'owner',
        },
      ],
    } as never)

    render(
      <MasterScreen
        token="token"
        runners={runners as never}
        onOpenJob={vi.fn()}
        focusMessageId={21}
        onFocusMessageConsumed={onFocusMessageConsumed}
      />,
    )

    expect(await screen.findByText('Need a rollout window')).toBeInTheDocument()
    expect(document.querySelector('[data-message-id="21"]')).not.toBeNull()
    await vi.waitFor(() => {
      expect(onFocusMessageConsumed).toHaveBeenCalledTimes(1)
    })
    expect(actions.setHistory).toHaveBeenCalledWith({ kind: 'roving' })
  })

  it('restores durable decision context with Task and conversation cross-links', async () => {
    const onOpenJob = vi.fn()
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      desk: {
        ...state.desk,
        decisions: [
          {
            id: 8,
            attention_item_id: 11,
            master_session_id: 9,
            origin_message_id: 21,
            requesting_job_id: 3,
            title: 'Choose rollout window',
            prompt: 'Which rollout window should the release use?',
            context: 'Both choices include two hours of planned downtime.',
            response_shape: {
              type: 'choice',
              choices: [
                { id: 'saturday', label: 'Saturday 02:00 UTC' },
                { id: 'sunday', label: 'Sunday 02:00 UTC' },
              ],
            },
            state: 'deferred',
            response: null,
            version: 2,
            created_at: '2026-01-01 00:00:00',
            updated_at: '2026-01-01 00:01:00',
            legacy_without_task: false,
            task: {
              id: 3,
              title: 'Review Task',
              status: 'review',
              engine: 'legacy',
            },
          },
        ],
      },
    } as never)
    render(
      <MasterScreen
        token="token"
        runners={runners as never}
        onOpenJob={onOpenJob}
      />,
    )

    expect(
      screen.getByText('Which rollout window should the release use?'),
    ).toBeInTheDocument()
    expect(screen.getByText('Deferred')).toBeInTheDocument()
    await userEvent.setup().click(
      screen.getByRole('button', { name: 'Open Task #3' }),
    )
    expect(onOpenJob).toHaveBeenCalledWith(3, 'legacy')
    await userEvent.setup().click(
      screen.getByRole('button', { name: 'Open Master conversation' }),
    )
    expect(actions.setHistory).toHaveBeenCalledWith({ kind: 'roving' })
  })

  it('shows bare master_decision attention while hiding ledger-backed duplicates', async () => {
    const onOpenJob = vi.fn()
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      desk: {
        ...state.desk,
        decisions: [
          {
            id: 8,
            attention_item_id: 11,
            master_session_id: 9,
            origin_message_id: 21,
            requesting_job_id: 3,
            title: 'Choose rollout window',
            prompt: 'Which rollout window should the release use?',
            context: 'Both choices include two hours of planned downtime.',
            response_shape: {
              type: 'choice',
              choices: [
                { id: 'saturday', label: 'Saturday 02:00 UTC' },
                { id: 'sunday', label: 'Sunday 02:00 UTC' },
              ],
            },
            state: 'pending',
            response: null,
            version: 1,
            created_at: '2026-01-01 00:00:00',
            updated_at: '2026-01-01 00:00:00',
            legacy_without_task: false,
            task: {
              id: 3,
              title: 'Review Task',
              status: 'review',
              engine: 'legacy',
            },
          },
        ],
        attention: [
          {
            id: 'attention:11',
            kind: 'master_decision',
            title: 'Choose rollout window',
            target: { view: 'master', decision_id: 8, job_id: 3 },
            inline_ok: false,
            actions: [],
            status: 'open',
            created_at: '2026-01-01 00:00:00',
            decision: {
              id: 8,
              title: 'Choose rollout window',
              prompt: 'Which rollout window should the release use?',
            },
          },
          {
            id: 'attention:99',
            kind: 'master_decision',
            title: 'Master could not start queued work',
            target: { view: 'master', job_id: 7 },
            inline_ok: false,
            actions: [],
            status: 'open',
            created_at: '2026-01-01 00:00:00',
          },
          {
            id: 'job:3',
            kind: 'job_review',
            title: 'Review Task needs review',
            target: { view: 'task', job_id: 3 },
            inline_ok: true,
            actions: ['approve', 'reject'],
            status: 'open',
            created_at: '2026-01-01 00:00:00',
          },
        ],
      },
    } as never)
    render(
      <MasterScreen
        token="token"
        runners={runners as never}
        onOpenJob={onOpenJob}
      />,
    )

    expect(
      screen.getByText('Which rollout window should the release use?'),
    ).toBeInTheDocument()
    expect(
      screen.getByText('Master could not start queued work'),
    ).toBeInTheDocument()
    expect(screen.getByText('Review Task needs review')).toBeInTheDocument()
    // ledger-backed duplicate title is only shown via the decision card prompt/context,
    // not as a second generic attention row heading
    expect(
      screen.getAllByText('Choose rollout window').length,
    ).toBeLessThanOrEqual(1)
    await userEvent.setup().click(
      screen.getByRole('button', { name: /Master could not start queued work/ }),
    )
    expect(onOpenJob).toHaveBeenCalledWith(7, undefined)
  })

  it('keeps Fleet Work, Decisions, and Safety as independent accordions with bounded lists', async () => {
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    const panels = document.querySelectorAll<HTMLDetailsElement>('.master-side-section')
    expect(panels).toHaveLength(3)
    expect([...panels].every(panel => panel.open)).toBe(true)

    await userEvent.setup().click(screen.getByText('Needs your attention'))
    expect(panels[1].open).toBe(false)
    expect(panels[0].open).toBe(true)
    expect(panels[2].open).toBe(true)

    const css = readFileSync(resolve(__dirname, '../styles.css'), 'utf8')
    expect(css).toMatch(/\.master-job-groups\s*\{\s*max-height:[\s\S]*?\* 3/)
    expect(css).toMatch(/\.master-needs-list\s*\{\s*list-style: none; max-height:[\s\S]*?\* 3/)
    expect(css).toMatch(/\.master-checkpoints\s*\{\s*list-style: none; max-height:[\s\S]*?\* 3/)
  })

  it('opens the Attention inbox from an attention row with no linked Task', async () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      desk: {
        ...state.desk,
        attention: [{
          id: 'sys:1',
          kind: 'system',
          title: 'A runner update is available',
          target: { view: 'inbox' },
          inline_ok: false,
          actions: [],
          status: 'open',
          created_at: '2026-01-01 00:00:00',
        }],
      },
    } as never)
    const before = window.location.href
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)

    await userEvent.setup().click(
      screen.getByRole('button', { name: /A runner update is available/ }),
    )

    expect(new URLSearchParams(window.location.search).get('view')).toBe('inbox')
    window.history.pushState(null, '', before)
  })

  it('shows an honest reconnect state without starting a polling fallback', () => {
    vi.mocked(useMasterState).mockReturnValue({
      ...state,
      connection: {
        state: 'retrying',
        resumeCursor: 12,
        reconnectCount: 1,
        error: '',
      },
    } as never)
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    expect(screen.getByText('Live updates are reconnecting')).toBeInTheDocument()
    expect(screen.getByText(/last saved state/)).toBeInTheDocument()
  })

  it('splits saving state between the backing-runner select and the Unattended pill', async () => {
    let resolveSave: (() => void) | null = null
    actions.updateSettings.mockImplementationOnce(
      () => new Promise<void>(resolve => { resolveSave = () => resolve() }),
    )
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    await userEvent.setup().click(screen.getByRole('button', { name: 'Unattended off' }))
    expect(screen.getByRole('button', { name: 'Saving...' })).toBeDisabled()
    expect(screen.getByRole('combobox', { name: 'Backing runner' })).toBeEnabled()
    resolveSave?.()
    expect(await screen.findByRole('button', { name: 'Unattended off' })).toBeEnabled()
  })
})

describe('formatBudget', () => {
  it('rounds minutes and hours, and stays honest under a minute', () => {
    expect(formatBudget(30)).toBe('<1m')
    expect(formatBudget(59)).toBe('<1m')
    expect(formatBudget(60)).toBe('1m')
    expect(formatBudget(14400)).toBe('4h')
  })
})

// --- Actionable fail-closed refusals (prune B5, #133) ------------------------
// Master runner conformance is a real, correct refusal: only an adapter that
// proves the chat-only boundary may back Master. Before B5 the owner met it as
// a disabled entry inside a closed <select> and a 409 on send - Delegate simply
// looked broken (evidence #115, C3).
describe('MasterScreen explains an ineligible backing runner', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(useMasterState).mockReturnValue(state as never)
    vi.mocked(getCommandCatalog).mockReturnValue(new Promise(() => {}))
    vi.mocked(listReferenceFiles).mockReturnValue(new Promise(() => {}))
    vi.mocked(listArtifacts).mockReturnValue(new Promise(() => {}))
  })

  it('names what is refused, why, and the next step', () => {
    const ineligible = [{
      id: 'codex',
      displayName: 'Codex',
      installed: true,
      runnable: true,
      masterChatOnly: true,
      masterEligible: false,
      masterUnavailableReason: 'Codex app-server 0.145.0 or newer is required',
    }]
    render(<MasterScreen token="token" runners={ineligible as never} onOpenJob={vi.fn()} />)

    const notice = screen.getByRole('alert')
    expect(notice).toHaveTextContent('Master cannot run on Codex')
    expect(notice).toHaveTextContent('Codex app-server 0.145.0 or newer is required')
    expect(notice).toHaveTextContent(/backing-runner menu/i)
  })

  it('says nothing when the backing runner is eligible', () => {
    render(<MasterScreen token="token" runners={runners as never} onOpenJob={vi.fn()} />)
    expect(screen.queryByText(/Master cannot run on/)).toBeNull()
  })
})
