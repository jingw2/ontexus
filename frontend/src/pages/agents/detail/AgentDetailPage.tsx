import { useCallback, useEffect, useState } from 'react'
import { useParams, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useAuthStore } from '@/stores/authStore'
import { agentDetailApi, type AgentDetail, type AgentVersion } from '@/api/agentDetail'
import { agentToolsApi } from '@/api/agentTools'
import AgentHeader from './AgentHeader'
import AgentInfoTab from './AgentInfoTab'
import SystemPromptTab from './SystemPromptTab'
import ToolConfigTab from './ToolConfigTab'
import MemoryConfigTab from './MemoryConfigTab'
import AgentApplicationTab from '../application/AgentApplicationTab'

type TabKey = 'basic' | 'prompt' | 'tools' | 'memory' | 'application'

const TABS: { key: TabKey; labelKey: string; fallback: string }[] = [
  { key: 'basic', labelKey: 'agent.detail.tab_basic', fallback: 'Basic' },
  { key: 'prompt', labelKey: 'agent.detail.tab_prompt', fallback: 'System Prompt' },
  { key: 'tools', labelKey: 'agent.detail.tab_tools', fallback: 'Tools' },
  { key: 'memory', labelKey: 'agent.detail.tab_memory', fallback: 'Memory' },
  { key: 'application', labelKey: 'agent.detail.tab_application', fallback: 'Agent Application' },
]

export default function AgentDetailPage() {
  const { id = '' } = useParams<{ id: string }>()
  const [searchParams, setSearchParams] = useSearchParams()
  const { t } = useTranslation()
  const role = useAuthStore(s => s.user?.role)
  const [agent, setAgent] = useState<AgentDetail | null>(null)
  const [versions, setVersions] = useState<AgentVersion[]>([])
  const [activeTab, setActiveTab] = useState<TabKey>('basic')
  const [loadError, setLoadError] = useState('')
  const [dirty, setDirty] = useState(false)
  const [reloadTick, setReloadTick] = useState(0)
  const requestedTab = searchParams.get('tab')
  const startRequested = searchParams.get('start') === '1'
  const [startInApplication, setStartInApplication] = useState(startRequested)

  useEffect(() => {
    if (!startRequested) return
    const next = new URLSearchParams(searchParams)
    next.delete('start')
    setSearchParams(next, { replace: true })
  }, [startRequested, searchParams, setSearchParams])

  useEffect(() => {
    let cancelled = false
    void Promise.resolve().then(() => { if (!cancelled) { setAgent(null); setLoadError('') } })
    Promise.all([agentDetailApi.get(id), agentDetailApi.versions(id)])
      .then(([detail, page]) => {
        if (cancelled) return
        setAgent(detail)
        setVersions(Array.isArray(page.items) ? page.items : [])
        setDirty(false)
        if (requestedTab === 'application') setActiveTab('application')
      })
      .catch(() => { if (!cancelled) setLoadError('AGENTS_DETAIL_LOAD_FAILED') })
    return () => { cancelled = true }
  }, [id, reloadTick, requestedTab])

  const reload = useCallback(() => setReloadTick(n => n + 1), [])

  const activeVersion = versions.find(v => v.version_no === agent?.version_no) ?? null
  const canEdit = role === 'editor' || role === 'admin'
  const boundOntologyId = activeVersion?.ontology_bindings?.[0]?.ontology_id ?? null

  // Persisted-binding evidence (`journey-agent-binding`): the active
  // version already carries `default_model_config_version_id` directly;
  // the bound ontology's currently published RELEASE id is only available
  // through its own tools read (`OntologyTools.release_id`).
  const [ontologyReleaseId, setOntologyReleaseId] = useState<string | null>(null)
  useEffect(() => {
    let cancelled = false
    void Promise.resolve().then(() => { if (!cancelled) setOntologyReleaseId(null) })
    if (!boundOntologyId) return () => { cancelled = true }
    agentToolsApi.listOntologyTools(boundOntologyId)
      .then(res => { if (!cancelled) setOntologyReleaseId(res.release_id) })
      .catch(() => { if (!cancelled) setOntologyReleaseId(null) })
    return () => { cancelled = true }
  }, [boundOntologyId])

  const handleSaved = useCallback(() => {
    setDirty(false)
    setReloadTick(n => n + 1)
  }, [])

  const setTab = useCallback((key: TabKey) => {
    if (dirty && !window.confirm(t('agent.detail.confirm_discard', '有未保存的修改，确定离开？'))) return
    setActiveTab(key)
  }, [dirty, t])

  if (loadError) {
    return (
      <div className="bg-red-50 border border-red-200 rounded-lg p-4 text-sm text-red-600" role="alert">
        <p>{t('agent.detail.load_failed', '加载失败')}</p>
        <button type="button" onClick={reload} className="mt-2 px-3 py-1 text-xs border border-red-300 rounded hover:bg-red-100">
          {t('agent.list.retry', 'Retry')}
        </button>
      </div>
    )
  }
  if (!agent) {
    return <div className="p-6 text-gray-400" data-testid="agent-detail-loading">{t('common.loading', '加载中...')}</div>
  }

  return (
    <div>
      <AgentHeader agent={agent} dirty={dirty} saving={false} />
      {activeVersion?.default_model_config_version_id && (
        <div data-testid="journey-agent-binding" className="text-xs text-gray-500 font-mono mb-3">
          model: <span data-testid="journey-model-id">{activeVersion.default_model_config_version_id}</span>
          {' · '}
          release: <span data-testid="journey-ontology-release">{ontologyReleaseId ?? ''}</span>
        </div>
      )}
      <div className="flex gap-1 border-b mb-4">
        {TABS.map(tab => (
          <button key={tab.key} type="button" onClick={() => setTab(tab.key)}
            className={`px-4 py-2 text-sm border-b-2 ${activeTab === tab.key ? 'border-black font-medium' : 'border-transparent text-gray-500 hover:text-black'}`}>
            {t(tab.labelKey, tab.fallback)}
          </button>
        ))}
      </div>

      {activeTab === 'basic' && (
        <AgentInfoTab agentId={id} activeVersion={activeVersion} versions={versions} canEdit={canEdit}
          onSaved={handleSaved} onReload={reload} onDirtyChange={setDirty} />
      )}
      {activeTab === 'prompt' && (
        <SystemPromptTab agentId={id} activeVersion={activeVersion} canEdit={canEdit}
          onSaved={handleSaved} onDirtyChange={setDirty} />
      )}
      {activeTab === 'tools' && (
        <ToolConfigTab agentId={id} activeVersion={activeVersion} canEdit={canEdit}
          onSaved={handleSaved} onDirtyChange={setDirty} />
      )}
      {activeTab === 'memory' && (
        <MemoryConfigTab agentId={id} activeVersion={activeVersion} canEdit={canEdit}
          onSaved={handleSaved} onDirtyChange={setDirty} />
      )}
      {activeTab === 'application' && (
        <AgentApplicationTab agentId={id} startNewSession={startInApplication}
          onStartConsumed={() => {
            setStartInApplication(false)
          }} />
      )}
    </div>
  )
}
