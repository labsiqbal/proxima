import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  CollaborationSettingsPanel,
  PermissionsPanel,
  SettingsScreen,
  TurnQuotaPanel,
  SETTINGS_SECTION_STORAGE_KEY,
  defaultSettingsSection,
  getLastSettingsSection,
  setLastSettingsSection,
  settingsPresetLabel,
  settingsPresets,
} from './SettingsScreen'

const getRunSettings = vi.fn()
const saveRunSettings = vi.fn()
const getPermissionSettings = vi.fn()
const savePermissionSettings = vi.fn()
const getCollaborationSettings = vi.fn()

vi.mock('../api/settings', () => ({
  getRunSettings: (...a: unknown[]) => getRunSettings(...a),
  saveRunSettings: (...a: unknown[]) => saveRunSettings(...a),
  getPermissionSettings: (...a: unknown[]) => getPermissionSettings(...a),
  savePermissionSettings: (...a: unknown[]) => savePermissionSettings(...a),
  getCollaborationSettings: (...a: unknown[]) => getCollaborationSettings(...a),
  // Referenced at module level by the media/satpam/skill panels; unused here.
  getSatpamSettings: () => new Promise(() => {}),
  saveSatpamSettings: () => new Promise(() => {}),
  getRecommendedTools: () => new Promise(() => {}),
  getSkillRoots: () => new Promise(() => {}),
  saveSkillRoots: () => new Promise(() => {}),
  getImageGenSettings: () => new Promise(() => {}),
  saveImageGenSettings: () => new Promise(() => {}),
  testImageGenSettings: () => new Promise(() => {}),
  getVideoGenSettings: () => new Promise(() => {}),
  saveVideoGenSettings: () => new Promise(() => {}),
  testVideoGenSettings: () => new Promise(() => {}),
}))

const runSettingsPayload = {
  run_timeout_seconds: 900,
  default_run_timeout_seconds: 900,
  min_seconds: 60,
  max_seconds: 7200,
  continuation_limit: 5,
}

describe('settingsPresets', () => {
  it('derives a round grid inside the backend min/max range', () => {
    expect(settingsPresets(60, 7200, 900)).toEqual([60, 300, 900, 1800, 7200])
  })

  it('keeps the current value even when it sits off the grid', () => {
    expect(settingsPresets(60, 7200, 1500)).toEqual([60, 300, 900, 1500, 1800, 7200])
    expect(settingsPresets(1, 10, 2)).toEqual([1, 2, 3, 6, 8, 10])
  })

  it('labels seconds compactly', () => {
    expect(settingsPresetLabel(15)).toBe('15s')
    expect(settingsPresetLabel(300)).toBe('5m')
    expect(settingsPresetLabel(3600)).toBe('1h')
    expect(settingsPresetLabel(450)).toBe('7m30s')
  })
})

describe('TurnQuotaPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getRunSettings.mockResolvedValue(runSettingsPayload)
    saveRunSettings.mockResolvedValue({ run_timeout_seconds: 1800, continuation_limit: 5 })
  })

  it('builds presets from the backend min/max and marks the current value', async () => {
    render(<TurnQuotaPanel token="t" />)

    expect(await screen.findByRole('button', { name: '15m' })).toHaveClass('active')
    expect(screen.getByRole('button', { name: '1m' })).toBeEnabled()
    expect(screen.getByRole('button', { name: '2h' })).toBeEnabled()
    expect(screen.getByText(/PROXIMA_RUN_CONTINUATION_LIMIT/)).toBeVisible()
  })

  it('saves the picked preset', async () => {
    const user = userEvent.setup()
    render(<TurnQuotaPanel token="t" />)

    await user.click(await screen.findByRole('button', { name: '30m' }))

    await waitFor(() => expect(saveRunSettings).toHaveBeenCalledWith('t', 1800))
  })

  it('shows an error and no fake presets when the load fails', async () => {
    getRunSettings.mockRejectedValue(new Error('connection refused'))
    render(<TurnQuotaPanel token="t" />)

    expect(await screen.findByText(/Could not load turn quota/)).toBeVisible()
    expect(screen.queryByRole('button', { name: '15m' })).toBeNull()
    expect(saveRunSettings).not.toHaveBeenCalled()
  })
})

describe('PermissionsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    getPermissionSettings.mockResolvedValue({ auto_approve: false })
  })

  it('disables the toggle and shows an error when the load fails', async () => {
    getPermissionSettings.mockRejectedValue(new Error('down'))
    render(<PermissionsPanel token="t" />)

    expect(await screen.findByText(/Could not load permission settings/)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Ask each time' })).toBeDisabled()
  })

  it('surfaces a save failure instead of silently bouncing', async () => {
    savePermissionSettings.mockRejectedValue(new Error('read-only'))
    const user = userEvent.setup()
    render(<PermissionsPanel token="t" />)

    const toggle = await screen.findByRole('button', { name: 'Ask each time' })
    await waitFor(() => expect(toggle).toBeEnabled())
    await user.click(toggle)

    expect(await screen.findByText(/Could not save/)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Ask each time' })).toBeInTheDocument()
  })
})

describe('CollaborationSettingsPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('disables the segmented controls and shows an error when the load fails', async () => {
    getCollaborationSettings.mockRejectedValue(new Error('down'))
    render(<CollaborationSettingsPanel token="t" />)

    expect(await screen.findByText(/Could not load collaboration settings/)).toBeVisible()
    for (const button of screen.getAllByRole('button', { name: '3' })) expect(button).toBeDisabled()
    expect(screen.getByRole('button', { name: '4' })).toBeDisabled()
  })
})

describe('SettingsScreen section memory (F10)', () => {
  beforeEach(() => {
    localStorage.clear()
  })

  it('round-trips the last-visited section and rejects unknown values', () => {
    expect(getLastSettingsSection()).toBeNull()
    setLastSettingsSection('media')
    expect(getLastSettingsSection()).toBe('media')
    localStorage.setItem(SETTINGS_SECTION_STORAGE_KEY, 'bogus')
    expect(getLastSettingsSection()).toBeNull()
  })

  it('defaults to the first Work setup section when nothing was visited', () => {
    expect(defaultSettingsSection()).toBe('projects')
  })

  const screenProps = {
    token: 't',
    user: { username: 'owner' } as never,
    profiles: [],
    projects: [],
    activeProject: null,
    onActiveProject: () => {},
    runners: [],
    onRefresh: async () => {},
    onTokenChange: () => {},
  }

  it('restores the last-visited section when no deep-link is given', async () => {
    localStorage.setItem(SETTINGS_SECTION_STORAGE_KEY, 'help')
    render(<SettingsScreen {...screenProps} />)

    expect(await screen.findByRole('heading', { level: 2, name: 'Help' })).toBeVisible()
  })

  it('remembers the section picked from the menu', async () => {
    localStorage.setItem(SETTINGS_SECTION_STORAGE_KEY, 'help')
    const user = userEvent.setup()
    render(<SettingsScreen {...screenProps} />)

    await user.click(await screen.findByRole('button', { name: /Account\. / }))

    expect(localStorage.getItem(SETTINGS_SECTION_STORAGE_KEY)).toBe('account')
    expect(await screen.findByRole('heading', { level: 2, name: 'Account' })).toBeVisible()
  })
})
