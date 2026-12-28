import '@/i18n'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { apiClientV2 } from '@/api/client'
import ConnectionsTab from './ConnectionsTab'
import { useAuthStore } from '@/stores/authStore'

vi.mock('@/api/client', () => ({
  apiClientV2: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))
// 访问授权入口会按行请求 grants 列表，它的行为在 SourceAccessDialog.test.tsx 里单独覆盖
vi.mock('@/components/SourceAccessDialog', () => ({ SourceAccessButton: () => null }))

function renderConnections(initialEntry = '/data/pipelines/connections') {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/data/pipelines/connections" element={<ConnectionsTab />} />
        <Route path="/data/pipelines" element={<p>pipeline-import-next</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('ConnectionsTab database connections', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    useAuthStore.setState({ user: { id: 'editor', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' } })
  })
  afterEach(() => useAuthStore.setState({ user: null, token: null }))

  it('lets viewers read connections without exposing editor-only actions', async () => {
    useAuthStore.setState({ user: { ...useAuthStore.getState().user!, role: 'viewer' } })
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([{ id: 'conn-1', name: 'Read-only connection', kind: 'mysql', status: 'active' }])
    renderConnections()
    await screen.findByText('Read-only connection')
    expect(screen.queryByRole('button', { name: /新建连接|new connection/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /发现数据表|discover tables/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /删除|delete/i })).toBeNull()
  })

  it('tests a database config before saving it', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([])
    vi.mocked(apiClientV2.post)
      .mockResolvedValueOnce({ success: true })
      .mockResolvedValueOnce({ id: 'conn-1' })
      .mockResolvedValueOnce([])
    renderConnections()

    await waitFor(() => expect(screen.getByRole('button', { name: /新建连接|new connection/i })).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /新建连接|new connection/i }))
    fireEvent.change(screen.getByLabelText(/连接名称|connection name/i), { target: { value: 'Runtime MySQL' } })
    fireEvent.click(screen.getByRole('button', { name: /测试连接|test connection/i }))

    await waitFor(() => expect(screen.getByText(/连接成功|connected/i)).toBeTruthy())
    expect(apiClientV2.post).toHaveBeenCalledWith('/connections/test-config', expect.objectContaining({ type: 'mysql' }))
  })

  it('drops a test result once the form config it was run against has changed', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([])
    let finish!: (value: { success: boolean }) => void
    vi.mocked(apiClientV2.post).mockReset()
    vi.mocked(apiClientV2.post).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }) as never)
    renderConnections()

    fireEvent.click(await screen.findByRole('button', { name: /新建连接|new connection/i }))
    fireEvent.click(screen.getByRole('button', { name: /测试连接|test connection/i }))
    fireEvent.change(screen.getByPlaceholderText('localhost'), { target: { value: 'other-host' } })
    await act(async () => { finish({ success: true }) })

    expect(screen.queryByText(/连接成功|connected/i)).toBeNull()
    expect(screen.getByRole('button', { name: /测试连接|test connection/i })).toBeEnabled()
  })

  it('discovers tables for a saved database connection', async () => {
    vi.mocked(apiClientV2.get)
      .mockResolvedValueOnce([{ id: 'conn-1', name: 'Runtime MySQL', kind: 'mysql', status: 'active' }])
      .mockResolvedValueOnce({ resources: ['codex_pipeline_probe'] })
    renderConnections()

    await waitFor(() => expect(screen.getByText('Runtime MySQL')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /发现数据表|discover tables/i }))
    await waitFor(() => expect(screen.getByText('codex_pipeline_probe')).toBeTruthy())
    expect(apiClientV2.get).toHaveBeenCalledWith('/connections/conn-1/resources')
    expect(screen.queryByRole('button', { name: /同步|sync/i })).toBeNull()
    expect(screen.getByText(/Pipeline Builder/)).toBeTruthy()
  })

  it('shows a resource discovery error instead of an empty table result', async () => {
    vi.mocked(apiClientV2.get)
      .mockResolvedValueOnce([{ id: 'conn-1', name: 'Runtime MySQL', kind: 'mysql', status: 'active' }])
      .mockRejectedValueOnce(new Error('database unavailable'))
    renderConnections()

    await waitFor(() => expect(screen.getByText('Runtime MySQL')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: /发现数据表|discover tables/i }))
    await waitFor(() => expect(screen.getByText('database unavailable')).toBeTruthy())
  })

  it('returns to the importing wizard after a file connection is saved', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([])
    vi.mocked(apiClientV2.post).mockResolvedValueOnce({ id: 'connection-1' })
    renderConnections('/data/pipelines/connections?return=/ontologies/new%3Fentry%3Dimport')

    fireEvent.click(await screen.findByRole('button', { name: /新建连接|new connection/i }))
    fireEvent.change(screen.getByLabelText(/连接名称|connection name/i), { target: { value: 'Supply chain files' } })
    fireEvent.click(screen.getByRole('button', { name: /保存|save/i }))

    expect(await screen.findByText('pipeline-import-next')).toBeTruthy()
    expect(apiClientV2.post).toHaveBeenCalledWith('/connections', expect.objectContaining({ name: 'Supply chain files' }))
  })
})
