import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import i18n from '../../i18n'
import { CoachProvider } from '../../hooks/useCoach'
import { CoachWindow } from './CoachWindow'

const api = vi.hoisted(() => ({ list: vi.fn(), messages: vi.fn(), active: vi.fn(), create: vi.fn(), send: vi.fn(), turn: vi.fn(), cancel: vi.fn() }))
vi.mock('../../services/coachApi', () => ({ coachApi: api }))
beforeEach(async () => {
  vi.clearAllMocks()
  sessionStorage.clear()
  await i18n.changeLanguage('en-US')
  api.list.mockResolvedValue({ conversations: [] })
  api.messages.mockResolvedValue({ messages: [] })
  api.active.mockResolvedValue({ turn: null })
  api.turn.mockResolvedValue({ turn_id: 't1', conversation_id: 'c1', status: 'succeeded', stopping: false, error_code: null, receipt: null })
})

it('sends explicit session-level read scope only when the server supports it and keeps toggles persistent across turns', async () => {
  api.active.mockResolvedValue({ turn: null, capabilities: { explicit_read_scope: true } })
  api.list.mockResolvedValue({ conversations: [{ conversation_id: 'c1', title: 'Training' }] })
  api.send.mockResolvedValue({ turn_id: 't1', conversation_id: 'c1', status: 'succeeded', stopping: false, error_code: null, receipt: null })
  render(<CoachProvider owner="consent"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  await screen.findByRole('heading', { name: 'Training' })
  const dietCheckbox = await screen.findByRole('checkbox', { name: 'Diet' })
  const trainingCheckbox = screen.getByRole('checkbox', { name: 'Training' })
  expect(dietCheckbox).toBeChecked()
  expect(trainingCheckbox).toBeChecked()
  // User revokes Diet access for this session
  fireEvent.click(dietCheckbox)
  expect(dietCheckbox).not.toBeChecked()

  fireEvent.change(screen.getByRole('textbox'), { target: { value: '卧推怎么安排' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send' }))
  await waitFor(() => expect(api.send).toHaveBeenCalledTimes(1))
  expect(api.send.mock.calls[0][1]).toMatchObject({ read_domains: ['profile', 'training'], question: '卧推怎么安排' })
  // Session-level scope persists instead of silently resetting
  expect(trainingCheckbox).toBeChecked()
  expect(dietCheckbox).not.toBeChecked()
})

it('allows revoking all private domains to send an explicit empty scope', async () => {
  api.active.mockResolvedValue({ turn: null, capabilities: { explicit_read_scope: true } })
  api.list.mockResolvedValue({ conversations: [{ conversation_id: 'c1', title: 'General advice' }] })
  api.send.mockResolvedValue({ turn_id: 't1', conversation_id: 'c1', status: 'running', stopping: false, error_code: null, receipt: null })
  render(<CoachProvider owner="no-consent"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Goal profile and health restrictions' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Training' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Diet' }))
  fireEvent.change(screen.getByRole('textbox'), { target: { value: '卧推怎么安排' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send' }))
  await waitFor(() => expect(api.send).toHaveBeenCalledTimes(1))
  expect(api.send.mock.calls[0][1]).toMatchObject({ read_domains: [] })
})

it('a new retry uses current session scope and does not silently restore read consent from the old turn', async () => {
  api.active.mockResolvedValue({ turn: null, capabilities: { explicit_read_scope: true } })
  api.list.mockResolvedValue({ conversations: [{ conversation_id: 'c1', title: 'Retry' }] })
  api.messages.mockResolvedValue({ messages: [{ message_id: 'm1', turn_id: 't1', role: 'user', body: '卧推怎么安排', created_at: '2026-11-05T00:00:00Z' }] })
  api.turn.mockResolvedValue({
    turn_id: 't1', conversation_id: 'c1', status: 'failed', stopping: false, error_code: 'MODEL_TIMEOUT',
    receipt: { context: { action: 'chat', surface: 'today', read_domains: ['diet'] } },
  })
  api.send.mockResolvedValue({ turn_id: 't2', conversation_id: 'c1', status: 'running', stopping: false, error_code: null, receipt: null })
  render(<CoachProvider owner="retry-consent"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  // Revoke all permissions before clicking Retry
  fireEvent.click(await screen.findByRole('checkbox', { name: 'Goal profile and health restrictions' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Training' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Diet' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Retry as a new request' }))
  await waitFor(() => expect(api.send).toHaveBeenCalledTimes(1))
  expect(api.send.mock.calls[0][1]).toMatchObject({ read_domains: [] })
})

it('hides the floating launcher on /coach and /settings routes and hands off to /coach from other routes', async () => {
  const { unmount } = render(
    <MemoryRouter initialEntries={['/coach']}>
      <CoachProvider owner="route-hide"><CoachWindow /></CoachProvider>
    </MemoryRouter>,
  )
  expect(screen.queryByRole('button', { name: 'Coach' })).not.toBeInTheDocument()
  unmount()

  const settingsView = render(
    <MemoryRouter initialEntries={['/settings/model']}>
      <CoachProvider owner="settings-hide"><CoachWindow /></CoachProvider>
    </MemoryRouter>,
  )
  expect(screen.queryByRole('button', { name: 'Coach' })).not.toBeInTheDocument()
  settingsView.unmount()

  render(
    <MemoryRouter initialEntries={['/']}>
      <CoachProvider owner="route-handoff">
        <Routes>
          <Route path="/" element={<><h1>Today view</h1><CoachWindow /></>} />
          <Route path="/coach" element={<><h1>Full coach workbench</h1><CoachWindow /></>} />
        </Routes>
      </CoachProvider>
    </MemoryRouter>,
  )
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  fireEvent.click(screen.getByRole('button', { name: 'Open in full workbench' }))
  expect(await screen.findByRole('heading', { name: 'Full coach workbench' })).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: 'Coach' })).not.toBeInTheDocument()
})

it('shows sources and date by default while keeping technical metadata collapsed', async () => {
  api.list.mockResolvedValue({ conversations: [{ conversation_id: 'c1', title: 'Saved' }] })
  api.messages.mockResolvedValue({ messages: [{ message_id: 'm1', turn_id: 't1', role: 'coach', body: 'Reviewed advice', created_at: '2026-10-19T00:00:00Z',
    metadata: { context: { date: '2026-10-19' }, sources: [{ source: 'kb', heading: 'Nutrition source' }], model: 'test-model' } }] })
  render(<CoachProvider owner="test"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  expect(await screen.findByText('Nutrition source')).toBeVisible()
  expect(screen.getByText(/2026-10-19/)).toBeVisible()
  expect(screen.getByText(/test-model/).closest('details')).not.toHaveAttribute('open')
  expect(api.send).not.toHaveBeenCalled()
})

it('has a centered non-modal dialog, and opening/resizing/minimizing do not call the model', async () => {
  render(<CoachProvider owner="test"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  const dialog = screen.getByRole('dialog', { name: 'Coach' })
  expect(dialog).not.toHaveAttribute('aria-modal', 'true')
  fireEvent.click(screen.getByRole('button', { name: 'Toggle maximize' }))
  expect(dialog).toHaveClass('coach-window-maximized')
  fireEvent.keyDown(dialog, { key: 'Escape' })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  expect(api.send).not.toHaveBeenCalled()
  expect(api.cancel).not.toHaveBeenCalled()
  await waitFor(() => expect(api.list).toHaveBeenCalledTimes(1))
})

it('keeps the unsent draft when minimized and never renders model text as HTML', async () => {
  api.list.mockResolvedValue({ conversations: [{ conversation_id: 'c1', title: 'Today' }] })
  api.messages.mockResolvedValue({ messages: [{ message_id: 'm1', turn_id: 't1', role: 'coach', body: '<script>bad()</script>Safe text', created_at: '2026-10-19T00:00:00Z' }] })
  const { container } = render(<CoachProvider owner="test"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  await screen.findByRole('heading', { name: 'Today' })
  fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Keep my question' } })
  fireEvent.click(screen.getByRole('button', { name: 'Minimize coach' }))
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  expect(screen.getByRole('textbox')).toHaveValue('Keep my question')
  expect(container.querySelector('script')).toBeNull()
})

it('retries only after an explicit click and reconstructs saved-object fields without server policy flags', async () => {
  api.list.mockResolvedValue({ conversations: [{ conversation_id: 'c1', title: 'Saved plan' }] })
  api.messages.mockResolvedValue({ messages: [{ message_id: 'm1', turn_id: 't1', role: 'user', body: 'Explain saved plan', created_at: '2026-10-19T00:00:00Z' }] })
  api.turn.mockResolvedValue({ turn_id: 't1', conversation_id: 'c1', status: 'failed', stopping: false, error_code: 'SAFE_ERROR',
    receipt: { context: { action: 'adjust_next_plan', surface: 'plan', plan_id: 'plan-12345678', language: 'en-US', answer_mode: 'brief', admitted_scope: true } } })
  api.send.mockResolvedValue({ turn_id: 't2', conversation_id: 'c1', status: 'running', stopping: false, error_code: null, receipt: null })
  render(<CoachProvider owner="retry"><CoachWindow /></CoachProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Coach' }))
  const retry = await screen.findByRole('button', { name: /Retry/ })
  expect(api.send).not.toHaveBeenCalled()
  fireEvent.click(retry)
  await waitFor(() => expect(api.send).toHaveBeenCalledTimes(1))
  const payload = api.send.mock.calls[0][1]
  expect(payload).toMatchObject({ question: 'Explain saved plan', action: 'adjust_next_plan', surface: 'plan', plan_id: 'plan-12345678' })
  expect(payload).not.toHaveProperty('admitted_scope')
})
