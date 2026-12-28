import '@/i18n'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import pipelinesApi from '@/api/v2/pipelines'
import curatedApi from '@/api/v2/curated'
import { ontologyApi } from '@/api/ontologies'
import { useAuthStore } from '@/stores/authStore'
import OntologyCreateWizard, { UserScopedOntologyCreateWizard } from './OntologyCreateWizard'

function renderWizard(component: React.ReactNode = <OntologyCreateWizard />, initialEntry = '/ontologies/new') {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/ontologies/new" element={component} />
          <Route path="/data/pipelines/connections" element={<p>connections-destination</p>} />
          <Route path="/ontologies" element={<p>ontology-list</p>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const draft = (userId: string, values: Record<string, unknown> = {}) => {
  localStorage.setItem(`ontexus:ontology-wizard:${userId}`, JSON.stringify({
    mode: 'pipeline_mapping', step: 'select_datasets', name: 'Supply Chain', domain: '供应链',
    desc: '', createdOntologyId: 'onto-1', selectedDatasetIds: [], ...values,
  }))
}

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
  useAuthStore.setState({ user: null, token: null })
})

beforeEach(() => {
  vi.spyOn(ontologyApi, 'get').mockResolvedValue({ id: 'onto-1' } as never)
})

describe('ontology create wizard recovery and review boundaries', () => {
  it('checks import prerequisites and reaches the existing source flow', async () => {
    useAuthStore.setState({ user: { id: 'importer', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    renderWizard(undefined, '/ontologies/new?entry=import')

    expect(await screen.findByRole('heading', { name: '先检查导入路径' })).toBeTruthy()
    expect(screen.getByText('当前账号拥有编辑权限。')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /使用已整理的数据/ }))
    expect(await screen.findByRole('heading', { name: '新建本体' })).toBeTruthy()
    expect(screen.getByText('🔄 Pipeline Mapping')).toBeTruthy()
  })

  it('does not create an empty ontology when prepared data is unavailable', async () => {
    useAuthStore.setState({ user: { id: 'importer-empty', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    const create = vi.spyOn(ontologyApi, 'create').mockResolvedValue({ id: 'should-not-exist' } as never)
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])
    renderWizard(undefined, '/ontologies/new?entry=import')

    fireEvent.click(await screen.findByRole('button', { name: /使用已整理的数据/ }))
    fireEvent.change(screen.getByPlaceholderText('本体名称'), { target: { value: 'Supply Chain' } })
    fireEvent.click(screen.getByRole('button', { name: '下一步' }))
    expect(await screen.findByText('当前没有可选择的已审批数据。请先准备并审批数据，再创建本体。')).toBeTruthy()
    expect(screen.getByRole('button', { name: '→ 前往数据管道' })).toBeTruthy()
    expect(create).not.toHaveBeenCalled()
  })

  it('keeps the no-empty-ontology guard after refreshing an import draft', async () => {
    useAuthStore.setState({ user: { id: 'importer-refresh', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    const create = vi.spyOn(ontologyApi, 'create').mockResolvedValue({ id: 'should-not-exist' } as never)
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])
    const first = renderWizard(undefined, '/ontologies/new?entry=import')
    fireEvent.click(await screen.findByRole('button', { name: /使用已整理的数据/ }))
    fireEvent.change(screen.getByPlaceholderText('本体名称'), { target: { value: 'Supply Chain' } })
    await waitFor(() => expect(localStorage.getItem('ontexus:ontology-wizard:importer-refresh')).toContain('preflightExisting'))
    first.unmount()

    renderWizard()
    fireEvent.click(await screen.findByRole('button', { name: '下一步' }))
    expect(await screen.findByText('当前没有可选择的已审批数据。请先准备并审批数据，再创建本体。')).toBeTruthy()
    expect(create).not.toHaveBeenCalled()
  })

  it('sends file and connection imports to the existing connection flow', async () => {
    useAuthStore.setState({ user: { id: 'importer-files', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    renderWizard(undefined, '/ontologies/new?entry=import')
    fireEvent.click(await screen.findByRole('button', { name: /添加文件或连接/ }))
    expect(await screen.findByText('connections-destination')).toBeTruthy()
  })

  it('explains the missing permission to a viewer without exposing import actions', async () => {
    useAuthStore.setState({ user: { id: 'viewer-import', username: 'viewer', email: '', role: 'viewer', is_active: true, created_at: '' }, token: 'v' })
    renderWizard(undefined, '/ontologies/new?entry=import')
    expect(await screen.findByText('当前账号可以查看已有资料，但没有导入权限。请联系管理员授予编辑权限。')).toBeTruthy()
    expect(screen.getByRole('button', { name: /添加文件或连接/ })).toBeDisabled()
    expect(screen.getByRole('button', { name: /使用已整理的数据/ })).toBeDisabled()
  })

  it('restores only the current user draft and remounts when identity changes', async () => {
    draft('alice')
    useAuthStore.setState({ user: { id: 'alice', username: 'alice', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'a' })
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])

    renderWizard(<UserScopedOntologyCreateWizard />)
    expect(await screen.findByRole('heading', { name: '选择数据集' })).toBeTruthy()

    useAuthStore.setState({ user: { id: 'bob', username: 'bob', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'b' })
    expect(await screen.findByText('选择构建方式')).toBeTruthy()
    expect(localStorage.getItem('ontexus:ontology-wizard:alice')).toContain('onto-1')
    expect(localStorage.getItem('ontexus:ontology-wizard:bob')).toBeNull()
  })

  it('distinguishes dataset loading failure from an authorized empty state and retries', async () => {
    useAuthStore.setState({ user: { id: 'editor-empty', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    draft('editor-empty')
    const pipelines = vi.spyOn(pipelinesApi, 'list')
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])

    renderWizard()
    expect(await screen.findByText('数据集加载失败')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByText('暂无已审批的结构化数据')).toBeTruthy()
    expect(screen.getByRole('button', { name: '→ 前往数据管道' })).toBeTruthy()
    expect(pipelines).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole('button', { name: '批准' })).toBeNull()
  })

  it('keeps pending data as a non-admin follow-up without exposing approval controls', async () => {
    useAuthStore.setState({ user: { id: 'editor-pending', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    draft('editor-pending')
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([
      { id: 'pending-1', name: 'Pending data', status: 'pending_review', row_count: 1, quality_score: 1 },
    ])

    renderWizard()
    expect(await screen.findByText('当前有 1 条待审批数据')).toBeTruthy()
    expect(screen.getByText('等待管理员审批')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '批准' })).toBeNull()
    expect(screen.queryByRole('button', { name: '前往审批结构化数据' })).toBeNull()
  })

  it('shows approval actions only to admins and keeps pending work actionable', async () => {
    useAuthStore.setState({ user: { id: 'admin', username: 'admin', email: '', role: 'admin', is_active: true, created_at: '' }, token: 'a' })
    draft('admin')
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([
      { id: 'curated-1', name: 'Supplier data', status: 'pending_review', row_count: 2, quality_score: 1 },
    ])

    renderWizard()
    await screen.findByText('当前有 1 条待审批数据')
    fireEvent.click(screen.getByRole('button', { name: '前往审批结构化数据' }))
    expect(await screen.findByText('审批结构化数据')).toBeTruthy()
    expect(screen.getByRole('button', { name: '批准' })).toBeTruthy()
  })

  it('blocks stale dataset selections after a dataset is removed or revoked', async () => {
    useAuthStore.setState({ user: { id: 'editor-stale', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    draft('editor-stale', { selectedDatasetIds: ['deleted-dataset'] })
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([
      { id: 'expired-dataset', name: 'Expired data', status: 'archived', row_count: 2, quality_score: 1 },
    ])

    renderWizard()
    expect(await screen.findByText('有 1 个已选数据集已不再可用。请清除后重新选择。')).toBeTruthy()
    const next = screen.getByRole('button', { name: /下一步：Mapping 配置/ })
    expect(next).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '清除无效选择' }))
    expect(screen.queryByText('有 1 个已选数据集已不再可用。请清除后重新选择。')).toBeNull()
    expect(next).toBeDisabled()
  })

  it('stops using a draft when its ontology is deleted or access is revoked', async () => {
    useAuthStore.setState({ user: { id: 'revoked', username: 'revoked', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'r' })
    draft('revoked')
    vi.spyOn(ontologyApi, 'get').mockRejectedValue(new Error('forbidden'))
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])

    renderWizard()
    expect(await screen.findByText('当前本体草稿已不可访问')).toBeTruthy()
    expect(screen.getAllByRole('button', { name: '放弃当前草稿' }).length).toBeGreaterThan(0)
  })

  it('clears an abandoned draft without creating another ontology', async () => {
    useAuthStore.setState({ user: { id: 'editor', username: 'editor', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'e' })
    draft('editor')
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])

    renderWizard()
    expect(await screen.findByRole('heading', { name: '选择数据集' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '放弃当前草稿' }))
    expect(await screen.findByText('ontology-list')).toBeTruthy()
    expect(localStorage.getItem('ontexus:ontology-wizard:editor')).toBeNull()
  })

  it('writes the created ontology before the dataset screen can be refreshed', async () => {
    useAuthStore.setState({ user: { id: 'creator', username: 'creator', email: '', role: 'editor', is_active: true, created_at: '' }, token: 'c' })
    const create = vi.spyOn(ontologyApi, 'create').mockResolvedValue({ id: 'onto-created' } as never)
    vi.spyOn(pipelinesApi, 'list').mockResolvedValue([])
    vi.spyOn(curatedApi, 'list').mockResolvedValue([])

    const first = renderWizard()
    fireEvent.click(screen.getByRole('button', { name: /Pipeline Mapping/ }))
    fireEvent.change(screen.getByPlaceholderText('本体名称'), { target: { value: 'Supply Chain' } })
    fireEvent.click(screen.getByRole('button', { name: '下一步' }))
    expect(await screen.findByRole('heading', { name: '选择数据集' })).toBeTruthy()
    expect(localStorage.getItem('ontexus:ontology-wizard:creator')).toContain('onto-created')
    expect(create).toHaveBeenCalledTimes(1)

    first.unmount()
    renderWizard()
    expect(await screen.findByRole('heading', { name: '选择数据集' })).toBeTruthy()
    await waitFor(() => expect(screen.queryByText('选择构建方式')).toBeNull())
  })
})
