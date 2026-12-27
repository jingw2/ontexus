import '@/i18n'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import SettingsPage from './SettingsPage'
import { settingsApi, usersApi } from '@/api/ontologies'

vi.mock('@/api/ontologies', () => ({
  settingsApi: {
    getRules: vi.fn(),
    updateRules: vi.fn(),
  },
  usersApi: {
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
  },
  promptApi: {
    list: vi.fn(),
    delete: vi.fn(),
  },
}))

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <SettingsPage />
    </QueryClientProvider>,
  )
}

describe('SettingsPage user roles', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(settingsApi.getRules).mockResolvedValue([])
    vi.mocked(usersApi.list).mockResolvedValue([])
    vi.mocked(usersApi.create).mockResolvedValue({})
  })

  it('sends the backend role value when an admin creates an editor', async () => {
    renderPage()
    await userEvent.click(screen.getByRole('button', { name: '用户管理' }))
    await userEvent.click(screen.getByRole('button', { name: '新建用户' }))
    await userEvent.type(screen.getByPlaceholderText('用户名 *'), 'builder')
    await userEvent.type(screen.getByPlaceholderText('密码 *'), 'secret')
    await userEvent.selectOptions(screen.getByRole('combobox'), 'editor')
    await userEvent.click(screen.getByRole('button', { name: '确认创建' }))

    expect(usersApi.create).toHaveBeenCalledWith(expect.objectContaining({
      username: 'builder', password: 'secret', role: 'editor',
    }))
  })
})
