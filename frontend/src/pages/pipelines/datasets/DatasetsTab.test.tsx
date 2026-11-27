import '@/i18n'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { apiClientV2 } from '@/api/client'
import DatasetsTab from './DatasetsTab'
import { useAuthStore } from '@/stores/authStore'

vi.mock('@/api/client', () => ({
  apiClientV2: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}))
vi.mock('@/components/SourceAccessDialog', () => ({ SourceAccessButton: () => null }))

describe('DatasetsTab preview', () => {
  beforeEach(() => {
    vi.mocked(apiClientV2.get).mockReset()
    useAuthStore.setState({ user: { id: 'viewer', username: 'viewer', email: '', role: 'viewer', is_active: true, created_at: '' } })
  })
  afterEach(() => useAuthStore.setState({ user: null, token: null }))

  it('shows the rows returned by the preview endpoint', async () => {
    vi.mocked(apiClientV2.get).mockImplementation(async (url: string) => {
      if (url === '/datasets') return [{ id: 'ds-1', name: 'orders', kind: 'structured' }]
      if (url === '/datasets/ds-1/schema') return { columns: [] }
      if (url === '/datasets/ds-1/versions') return [{ id: 'v-1', version_no: 1, rowcount: 1 }]
      // 预览接口直接返回行数组
      if (url.startsWith('/datasets/ds-1/versions/1/preview')) return [{ order_id: 'ORD-7', attrs: { tier: 'gold' } }]
      throw new Error(`unexpected ${url}`)
    })
    render(<DatasetsTab />)
    fireEvent.click(await screen.findByText('orders'))
    fireEvent.click(await screen.findByRole('button', { name: /预览|preview/i }))
    expect(await screen.findByText('ORD-7')).toBeTruthy()
    expect(screen.getByText('{"tier":"gold"}')).toBeTruthy()
  })

  it('aligns preview values to headers when row keys differ', async () => {
    vi.mocked(apiClientV2.get).mockImplementation(async (url: string) => {
      if (url === '/datasets') return [{ id: 'ds-1', name: 'orders', kind: 'structured' }]
      if (url === '/datasets/ds-1/schema') return { columns: [] }
      if (url === '/datasets/ds-1/versions') return [{ id: 'v-1', version_no: 1, rowcount: 2 }]
      if (url.startsWith('/datasets/ds-1/versions/1/preview')) {
        return [{ name: 'Alice', age: 30 }, { age: 40, name: 'Bob' }, { name: 'Carol' }]
      }
      throw new Error(`unexpected ${url}`)
    })

    render(<DatasetsTab />)
    fireEvent.click(await screen.findByText('orders'))
    fireEvent.click(await screen.findByRole('button', { name: /预览|preview/i }))
    const table = await screen.findByRole('table')
    const rows = within(table).getAllByRole('row')
    expect(within(rows[0]).getAllByRole('columnheader').map(cell => cell.textContent)).toEqual(['name', 'age'])
    expect(within(rows[2]).getAllByRole('cell').map(cell => cell.textContent)).toEqual(['Bob', '40'])
    expect(within(rows[3]).getAllByRole('cell').map(cell => cell.textContent)).toEqual(['Carol', ''])
  })
})
