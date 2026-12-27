import '@/i18n'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import OverviewPage from './OverviewPage'
import { useAuthStore } from '@/stores/authStore'

const server = setupServer()

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterEach(() => {
  server.resetHandlers()
  useAuthStore.setState({ user: null, token: null })
})
afterAll(() => server.close())

const EMPTY_STATS = {
  ontology_count: 0,
  entity_count: 0,
  logic_count: 0,
  action_count: 0,
  recent_ontologies: [],
  domain_counts: {},
  status_counts: {},
}

function renderPage(role: 'viewer' | 'editor' | 'admin') {
  useAuthStore.setState({
    user: { id: 'u-1', username: 'user', email: 'user@example.test', role, is_active: true, created_at: '2026-01-01T00:00:00Z' },
    token: 'token',
  })
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={['/overview']}>
        <Routes>
          <Route path="/overview" element={<OverviewPage />} />
          <Route path="/agents" element={<div>agents destination</div>} />
          <Route path="/ontologies/new" element={<OntologyCreateDestination />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function OntologyCreateDestination() {
  const location = useLocation()
  return <p>ontology create destination {location.search}</p>
}

describe('OverviewPage role-aware empty and error states', () => {
  it('gives a viewer a usable route when no ontology is visible', async () => {
    server.use(http.get('*/api/v1/overview/stats', () => HttpResponse.json({ data: EMPTY_STATS, message: 'ok' })))
    renderPage('viewer')

    expect(await screen.findByText('先核对供应链案例')).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: '查看可用智能体' }))
    expect(await screen.findByText('agents destination')).toBeTruthy()
  })

  it('gives an editor a route to create an ontology when no ontology exists', async () => {
    server.use(http.get('*/api/v1/overview/stats', () => HttpResponse.json({ data: EMPTY_STATS, message: 'ok' })))
    renderPage('editor')

    expect(await screen.findByText('先看一个可核查案例，或导入自己的资料')).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: /导入自己的资料/ }))
    expect(await screen.findByText('ontology create destination ?entry=import')).toBeTruthy()
  })

  it('distinguishes a failed stats request and lets the user retry', async () => {
    let attempts = 0
    server.use(http.get('*/api/v1/overview/stats', () => {
      attempts += 1
      if (attempts === 1) return HttpResponse.json({ detail: 'temporarily unavailable' }, { status: 503 })
      return HttpResponse.json({ data: { ...EMPTY_STATS, ontology_count: 1 }, message: 'ok' })
    }))
    renderPage('viewer')

    expect(await screen.findByText('概览加载失败，请重试')).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByText('1')).toBeTruthy()
    expect(attempts).toBe(2)
  })
})
