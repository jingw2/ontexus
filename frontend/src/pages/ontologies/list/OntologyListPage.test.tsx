import '@/i18n'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import OntologyListPage from './OntologyListPage'
import { useAuthStore } from '@/stores/authStore'

const server = setupServer()

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterEach(() => {
  server.resetHandlers()
  localStorage.clear()
  useAuthStore.setState({ user: null, token: null })
})
afterAll(() => server.close())

const ITEM = {
  id: 'onto-1', name: 'Supply Chain', domain: '供应链', build_mode: 'pipeline_mapping',
  entity_count: 2, relation_count: 1, status: 'published', created_at: '2026-01-01T00:00:00Z',
}

function renderPage(role: 'viewer' | 'editor' | 'admin') {
  useAuthStore.setState({
    user: { id: 'u-1', username: 'user', email: 'user@example.test', role, is_active: true, created_at: '2026-01-01T00:00:00Z' },
    token: 'token',
  })
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={['/ontologies']}>
        <Routes>
          <Route path="/ontologies" element={<OntologyListPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('OntologyListPage role affordances', () => {
  beforeEach(() => {
    server.use(http.get('*/api/v1/ontologies', () => HttpResponse.json({ data: { items: [ITEM], total: 1, page: 1, page_size: 1000 }, message: 'ok' })))
  })

  it('does not expose create or delete controls to a viewer', async () => {
    renderPage('viewer')

    expect(await screen.findByText('Supply Chain')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /创建本体|Create ontology/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /删除|Delete/ })).toBeNull()
    expect(screen.queryByRole('checkbox')).toBeNull()
    expect(screen.getByRole('button', { name: /查看|View/ })).toBeTruthy()
  })

  it('allows an editor to create but not delete an ontology', async () => {
    renderPage('editor')

    expect(await screen.findByText('Supply Chain')).toBeTruthy()
    expect(screen.getByRole('button', { name: /创建本体|Create ontology/ })).toBeTruthy()
    expect(screen.queryByRole('button', { name: /删除|Delete/ })).toBeNull()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })

  it('keeps create and delete controls for an admin', async () => {
    renderPage('admin')

    expect(await screen.findByText('Supply Chain')).toBeTruthy()
    expect(screen.getByRole('button', { name: /创建本体|Create ontology/ })).toBeTruthy()
    expect(screen.getByRole('button', { name: /删除|Delete/ })).toBeTruthy()
    expect(screen.getAllByRole('checkbox').length).toBeGreaterThan(0)
  })

  it('offers a clear continuation entry for the current user draft', async () => {
    localStorage.setItem('ontexus:ontology-wizard:u-1', JSON.stringify({
      mode: 'pipeline_mapping', step: 'select_datasets', name: 'Supply Chain',
      domain: '供应链', desc: '', createdOntologyId: 'onto-1', selectedDatasetIds: [],
    }))
    renderPage('editor')

    expect(await screen.findByText('Supply Chain')).toBeTruthy()
    expect(screen.getByRole('button', { name: '继续创建' })).toBeTruthy()
  })
})
