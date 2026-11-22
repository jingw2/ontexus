import '@/i18n'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { apiClient, apiClientV2 } from '@/api/client'
import { useAuthStore } from '@/stores/authStore'
import SourceQuarantinePanel from './SourceQuarantinePanel'

vi.mock('@/api/client', () => ({
  apiClient: { get: vi.fn() },
  apiClientV2: { get: vi.fn(), post: vi.fn() },
}))

const asRole = (role: 'admin' | 'editor' | 'viewer') =>
  useAuthStore.setState({ user: { id: 'me', username: 'me', email: '', role, is_active: true, created_at: '' } })

const item = {
  kind: 'connection', id: 'c-9', name: 'Legacy ERP', security_domain_id: 'dom', created_by: 'u-2',
  created_by_active: true, created_by_role: 'editor', suggested_owner_id: 'u-2', dependent_dataset_count: 2,
  referencing_pipeline_ids: ['p-1'],
}

describe('SourceQuarantinePanel', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => useAuthStore.setState({ user: null, token: null }))

  it('renders nothing for non-admins', () => {
    asRole('editor')
    const { container } = render(<SourceQuarantinePanel />)
    expect(container.innerHTML).toBe('')
    expect(apiClientV2.get).not.toHaveBeenCalled()
  })

  it('claims a source for the suggested owner by default', async () => {
    asRole('admin')
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([item]).mockResolvedValueOnce([])
    vi.mocked(apiClient.get).mockResolvedValueOnce([
      { id: 'u-2', username: 'alice', role: 'editor' }, { id: 'u-3', username: 'bob', role: 'admin' },
      { id: 'u-4', username: 'carol', role: 'viewer' },
    ])
    vi.mocked(apiClientV2.post).mockResolvedValueOnce({})
    render(<SourceQuarantinePanel />)
    expect(await screen.findByText('Legacy ERP')).toBeTruthy()
    await screen.findByRole('option', { name: /alice/ })
    expect(screen.queryByRole('option', { name: /carol/ })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /认领/ }))
    await waitFor(() => expect(apiClientV2.post).toHaveBeenCalledWith(
      '/source-access/quarantine/claims', { connection_id: 'c-9', owner_user_id: 'u-2' }))
  })
})
