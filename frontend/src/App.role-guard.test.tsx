import '@/i18n'
import { afterAll, afterEach, beforeAll, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import App from './App'
import { useAuthStore } from '@/stores/authStore'

const server = setupServer(
  http.get('*/api/v1/overview/stats', () => HttpResponse.json({
    data: { ontology_count: 0, entity_count: 0, logic_count: 0, action_count: 0, recent_ontologies: [], domain_counts: {}, status_counts: {} },
    message: 'ok',
  })),
)

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterEach(() => {
  server.resetHandlers()
  useAuthStore.setState({ user: null, token: null })
  window.history.pushState({}, '', '/')
})
afterAll(() => server.close())

it('redirects a viewer away from the ontology creation route', async () => {
  useAuthStore.setState({
    user: { id: 'u-1', username: 'viewer', email: 'viewer@example.test', role: 'viewer', is_active: true, created_at: '2026-01-01T00:00:00Z' },
    token: 'token',
  })
  window.history.pushState({}, '', '/ontologies/new')

  render(<App />)

  expect(await screen.findByText('概览')).toBeTruthy()
  expect(screen.queryByText('新建本体')).toBeNull()
})
