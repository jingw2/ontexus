import '@/i18n'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { apiClient, apiClientV2 } from '@/api/client'
import SourceAccessDialog, { SourceAccessButton } from './SourceAccessDialog'

vi.mock('@/api/client', () => ({
  apiClient: { get: vi.fn() },
  apiClientV2: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
}))

const roleGrant = {
  id: 'g-1', subject_role: 'editor', subject_user_id: null, capabilities: ['read'], revision: 1, status: 'active',
  valid_from: null, valid_until: null,
}
const managerGrant = {
  id: 'g-2', subject_role: null, subject_user_id: 'u-1', capabilities: ['manage', 'read'], revision: 3,
  status: 'active', valid_from: null, valid_until: null,
}

describe('SourceAccessDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(apiClient.get).mockRejectedValue({ detail: 'forbidden' })
  })

  it('lists role grants for a connection', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([roleGrant])
    render(<SourceAccessDialog target={{ kind: 'connection', id: 'c-1' }} onClose={() => {}} />)
    expect(await screen.findByText(/角色：editor/)).toBeTruthy()
    expect(apiClientV2.get).toHaveBeenCalledWith('/source-access/connections/c-1/grants')
  })

  it('reloads the grants after adding one', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([]).mockResolvedValueOnce([roleGrant])
    vi.mocked(apiClientV2.post).mockResolvedValueOnce(roleGrant)
    render(<SourceAccessDialog target={{ kind: 'connection', id: 'c-1' }} onClose={() => {}} />)
    await waitFor(() => expect(apiClientV2.get).toHaveBeenCalledTimes(1))
    fireEvent.change(screen.getByLabelText(/授权对象/), { target: { value: 'editor' } })
    fireEvent.click(screen.getByRole('button', { name: /添加授权/ }))
    expect(await screen.findByText(/角色：editor/)).toBeTruthy()
    expect(apiClientV2.post).toHaveBeenCalledWith('/source-access/grants', expect.objectContaining({
      connection_id: 'c-1', subject_role: 'editor', capabilities: ['read'],
    }))
  })

  it('explains LAST_MANAGER when revoking the last manage grant', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([managerGrant])
    vi.mocked(apiClientV2.post).mockRejectedValueOnce({ detail: 'LAST_MANAGER' })
    render(<SourceAccessDialog target={{ kind: 'connection', id: 'c-1' }} onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /撤销/ }))
    expect(await screen.findByText(/至少保留一个可管理/)).toBeTruthy()
    expect(apiClientV2.post).toHaveBeenCalledWith('/source-access/grants/g-2/revoke', { base_revision: 3 })
  })

  it('switches a dataset to restricted', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValue([])
    vi.mocked(apiClientV2.put).mockResolvedValueOnce({ id: 'd-1', access_mode: 'restricted' })
    render(<SourceAccessDialog target={{ kind: 'dataset', id: 'd-1', accessMode: 'inherit' }} onClose={() => {}} />)
    fireEvent.click(await screen.findByLabelText(/单独授权/))
    await waitFor(() => expect(apiClientV2.put).toHaveBeenCalledWith(
      '/source-access/datasets/d-1/access-mode', { access_mode: 'restricted' }))
  })
})

describe('SourceAccessButton', () => {
  beforeEach(() => vi.clearAllMocks())

  it('stays hidden when the grants list is not readable', async () => {
    vi.mocked(apiClientV2.get).mockRejectedValueOnce({ detail: 'SOURCE_CAPABILITY_REQUIRED' })
    render(<SourceAccessButton target={{ kind: 'connection', id: 'c-1' }} />)
    await waitFor(() => expect(apiClientV2.get).toHaveBeenCalled())
    expect(screen.queryByRole('button', { name: /访问授权/ })).toBeNull()
  })

  it('shows the entry when the grants list loads', async () => {
    vi.mocked(apiClientV2.get).mockResolvedValueOnce([])
    render(<SourceAccessButton target={{ kind: 'connection', id: 'c-1' }} />)
    expect(await screen.findByRole('button', { name: /访问授权/ })).toBeTruthy()
  })
})
