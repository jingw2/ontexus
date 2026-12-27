import '@/i18n'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { http, HttpResponse } from 'msw'
import { setupServer } from 'msw/node'
import { MemoryRouter, Routes, Route, useParams } from 'react-router-dom'

const server = setupServer()

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }))
afterEach(() => server.resetHandlers())
afterAll(() => server.close())

beforeEach(() => {
  server.use(
    http.get('*/api/v1/agents/catalog/ontologies', () =>
      HttpResponse.json({ data: { items: [], next_cursor: null, has_more: false }, message: 'ok' })),
    http.get('*/api/v1/agents/catalog/external-tools', () =>
      HttpResponse.json({ data: { items: [] }, message: 'ok' })),
    http.get('*/api/v1/agents/catalog/skills', () =>
      HttpResponse.json({ data: { items: [] }, message: 'ok' })),
  )
})

function DetailStub() {
  const { id } = useParams<{ id: string }>()
  return <div>DETAIL:{id}</div>
}

async function renderWizard(initialEntry = '/agents/new') {
  const { default: AgentCreateWizard } = await import('./AgentCreateWizard')
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes>
        <Route path="/agents/new" element={<AgentCreateWizard />} />
        <Route path="/agents/:id" element={<DetailStub />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('P2C-DETAIL create wizard', () => {
  it('creates an agent with the chosen model and navigates to the detail page', async () => {
    let createdBody: Record<string, unknown> | null = null
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [
          { id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', provider: 'openai', version_no: 3, behavior_hash: 'h' + '0'.repeat(63) },
          { id: 'm-2', name: 'claude-3', provider: 'anthropic', version_no: 1, behavior_hash: 'i' + '0'.repeat(63) },
        ], next_cursor: null, has_more: false }, message: 'ok' })),
      http.post('*/api/v1/agents', async ({ request }) => {
        createdBody = await request.json() as Record<string, unknown>
        return HttpResponse.json({ data: { agent_id: 'a-new', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })
      }),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(3))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await userEvent.type(screen.getByLabelText('初始系统提示词'), 'Be concise')
    await userEvent.click(screen.getByRole('button', { name: '创建' }))
    await waitFor(() => expect(createdBody).not.toBeNull())
    expect(createdBody).toMatchObject({
      name: 'New Agent',
      default_model_config_version_id: 'm-1',
      default_model_name: 'gpt-4o',
      system_prompt: 'Be concise',
      memory_settings: {},
    })
    expect(screen.getByText('DETAIL:a-new')).toBeTruthy()
  })

  it('disables submit until a name and model are chosen', async () => {
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 3 }], next_cursor: null, has_more: false }, message: 'ok' })),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    expect((screen.getByRole('button', { name: '创建' }) as HTMLButtonElement).disabled).toBe(true)
    await userEvent.type(screen.getByLabelText('名称'), 'X')
    expect((screen.getByRole('button', { name: '创建' }) as HTMLButtonElement).disabled).toBe(true)
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    expect((screen.getByRole('button', { name: '创建' }) as HTMLButtonElement).disabled).toBe(false)
  })

  it('keeps the ordinary create flow available when the ontology catalog fails', async () => {
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 3 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ error: { code: 'CATALOG_UNAVAILABLE' } }, { status: 503 })),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    expect((screen.getByRole('button', { name: '创建' }) as HTMLButtonElement).disabled).toBe(false)
  })

  it('binds a chosen ontology inline on create', async () => {
    let createdBody: Record<string, unknown> | null = null
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 1 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ data: { items: [{ id: 'o-1', name: 'Supply Ontology', status: 'published' }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/external-tools', () =>
        HttpResponse.json({ data: { items: [] }, message: 'ok' })),
      http.get('*/api/v1/ontologies/o-1/tools', () =>
        HttpResponse.json({ data: { ontology_id: 'o-1', published: true, release_id: 'r-1', tools: [] }, message: 'ok' })),
      http.post('*/api/v1/agents', async ({ request }) => {
        createdBody = await request.json() as Record<string, unknown>
        return HttpResponse.json({ data: { agent_id: 'a-new', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })
      }),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await userEvent.selectOptions(screen.getByTestId('ontology-picker'), 'o-1')
    await userEvent.click(screen.getByRole('button', { name: '创建' }))
    await waitFor(() => expect(createdBody).not.toBeNull())
    expect(createdBody!.ontology_bindings).toMatchObject([{ ontology_id: 'o-1' }])
  })

  it('prebinds the ontology and hands the new Agent into a fresh application session', async () => {
    let createdBody: Record<string, unknown> | null = null
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 1 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ data: { items: [{ id: 'o-1', name: 'Supply Ontology', status: 'published' }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/external-tools', () =>
        HttpResponse.json({ data: { items: [] }, message: 'ok' })),
      http.get('*/api/v1/ontologies/o-1/tools', () =>
        HttpResponse.json({ data: { ontology_id: 'o-1', published: true, release_id: 'r-1', tools: [
          { descriptor_id: 'read-1', version: 1, source_kind: 'builtin', source_id: 'read-1', category: 'query', capability: 'read_instances', timeout_ms: 1000, result_limit: 20, descriptor_hash: 'r' },
          { descriptor_id: 'write-1', version: 1, source_kind: 'action', source_id: 'write-1', category: 'action', capability: 'execute_instance_action', timeout_ms: 1000, result_limit: 20, descriptor_hash: 'w' },
        ] }, message: 'ok' })),
      http.post('*/api/v1/agents', async ({ request }) => {
        createdBody = await request.json() as Record<string, unknown>
        return HttpResponse.json({ data: { agent_id: 'a-start', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })
      }),
    )
    await renderWizard('/agents/new?ontologyId=o-1&start=1')
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await waitFor(() => expect((screen.getByLabelText('名称') as HTMLInputElement).value).toBe('Supply Ontology Agent'))
    expect((screen.getByTestId('ontology-picker') as HTMLSelectElement).disabled).toBe(true)
    await waitFor(() => expect((screen.getByTestId('category-o-1-action') as HTMLInputElement).checked).toBe(false))
    expect((screen.getByTestId('category-o-1-query') as HTMLInputElement).checked).toBe(true)
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await userEvent.click(screen.getByRole('button', { name: '创建' }))
    await waitFor(() => expect(createdBody).not.toBeNull())
    expect(createdBody!.ontology_bindings).toMatchObject([{ ontology_id: 'o-1' }])
    expect(screen.getByText('DETAIL:a-start')).toBeTruthy()
  })

  it('binds pending external tools after create and navigates on full success', async () => {
    const bindCalls: string[] = []
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 1 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ data: { items: [], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/external-tools', () =>
        HttpResponse.json({ data: { items: [
          { tool_connection_version_id: 'tcv-1', connection_id: 'c-1', version_no: 1,
            provider_id: 'p-1', provider_name: 'Web Search', provider_kind: 'search', health_status: 'healthy' },
        ] }, message: 'ok' })),
      http.post('*/api/v1/agents', () =>
        HttpResponse.json({ data: { agent_id: 'a-new', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })),
      http.post('*/api/v1/agents/a-new/versions/v-1/external-tools', async ({ request }) => {
        const body = await request.json() as { alias: string }
        bindCalls.push(body.alias)
        return HttpResponse.json({ data: { id: 'aetb-1', alias: body.alias, tool_connection_version_id: 'tcv-1' }, message: 'ok' }, { status: 201 })
      }),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await waitFor(() => expect(screen.getByTestId('add-external-tool')).toBeTruthy())
    await userEvent.click(screen.getByTestId('add-external-tool'))
    await userEvent.click(screen.getByTestId('confirm-add-tool'))
    await userEvent.click(screen.getByRole('button', { name: '创建' }))
    await waitFor(() => expect(bindCalls.length).toBe(1))
    expect(screen.getByText('DETAIL:a-new')).toBeTruthy()
  })

  it('shows a recovery banner instead of auto-navigating when an external-tool bind fails', async () => {
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 1 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ data: { items: [], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/external-tools', () =>
        HttpResponse.json({ data: { items: [
          { tool_connection_version_id: 'tcv-1', connection_id: 'c-1', version_no: 1,
            provider_id: 'p-1', provider_name: 'Web Search', provider_kind: 'search', health_status: 'healthy' },
        ] }, message: 'ok' })),
      http.post('*/api/v1/agents', () =>
        HttpResponse.json({ data: { agent_id: 'a-new', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })),
      http.post('*/api/v1/agents/a-new/versions/v-1/external-tools', () =>
        HttpResponse.json({ error: { code: 'EXTERNAL_TOOL_VERSION_NOT_APPROVED' } }, { status: 422 })),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await waitFor(() => expect(screen.getByTestId('add-external-tool')).toBeTruthy())
    await userEvent.click(screen.getByTestId('add-external-tool'))
    await userEvent.click(screen.getByTestId('confirm-add-tool'))
    await userEvent.click(screen.getByRole('button', { name: '创建' }))
    await waitFor(() => expect(screen.getByText('前往详情页处理')).toBeTruthy())
    expect(screen.queryByText('DETAIL:a-new')).toBeNull()
    await userEvent.click(screen.getByText('前往详情页处理'))
    expect(screen.getByText('DETAIL:a-new')).toBeTruthy()
  })

  it('disables the submit button and refuses a second create after a partial bind failure', async () => {
    let createCalls = 0
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 1 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ data: { items: [], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/external-tools', () =>
        HttpResponse.json({ data: { items: [
          { tool_connection_version_id: 'tcv-1', connection_id: 'c-1', version_no: 1,
            provider_id: 'p-1', provider_name: 'Web Search', provider_kind: 'search', health_status: 'healthy' },
        ] }, message: 'ok' })),
      http.post('*/api/v1/agents', () => {
        createCalls += 1
        return HttpResponse.json({ data: { agent_id: 'a-new', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })
      }),
      http.post('*/api/v1/agents/a-new/versions/v-1/external-tools', () =>
        HttpResponse.json({ error: { code: 'EXTERNAL_TOOL_VERSION_NOT_APPROVED' } }, { status: 422 })),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await waitFor(() => expect(screen.getByTestId('add-external-tool')).toBeTruthy())
    await userEvent.click(screen.getByTestId('add-external-tool'))
    await userEvent.click(screen.getByTestId('confirm-add-tool'))
    const submitButton = screen.getByRole('button', { name: '创建' }) as HTMLButtonElement
    await userEvent.click(submitButton)
    await waitFor(() => expect(screen.getByText('前往详情页处理')).toBeTruthy())
    expect(createCalls).toBe(1)
    expect(submitButton.disabled).toBe(true)
    // simulate a retry gesture bypassing the disabled attribute (e.g. Enter in a field)
    fireEvent.submit(screen.getByTestId('agent-create-wizard'))
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(createCalls).toBe(1)
  })

  it('binding an alias with Enter does not submit the outer create form', async () => {
    let createCalls = 0
    server.use(
      http.get('*/api/v1/agents/catalog/models', () =>
        HttpResponse.json({ data: { items: [{ id: 'm-1', name: 'gpt-4o', model_name: 'gpt-4o', version_no: 1 }], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/ontologies', () =>
        HttpResponse.json({ data: { items: [], next_cursor: null, has_more: false }, message: 'ok' })),
      http.get('*/api/v1/agents/catalog/external-tools', () =>
        HttpResponse.json({ data: { items: [
          { tool_connection_version_id: 'tcv-1', connection_id: 'c-1', version_no: 1,
            provider_id: 'p-1', provider_name: 'Web Search', provider_kind: 'search', health_status: 'healthy' },
        ] }, message: 'ok' })),
      http.post('*/api/v1/agents', () => {
        createCalls += 1
        return HttpResponse.json({ data: { agent_id: 'a-new', version_id: 'v-1', version_no: 1, config_hash: 'c' + '0'.repeat(63) }, message: 'ok' }, { status: 201 })
      }),
    )
    await renderWizard()
    await waitFor(() => expect((screen.getByLabelText('模型') as HTMLSelectElement).options.length).toBe(2))
    await userEvent.type(screen.getByLabelText('名称'), 'New Agent')
    await userEvent.selectOptions(screen.getByLabelText('模型'), 'm-1::gpt-4o')
    await waitFor(() => expect(screen.getByTestId('add-external-tool')).toBeTruthy())
    await userEvent.click(screen.getByTestId('add-external-tool'))
    const aliasInput = screen.getByTestId('add-tool-alias')
    await userEvent.type(aliasInput, '{Enter}')
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(createCalls).toBe(0)
  })
})
