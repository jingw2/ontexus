import { useState, useEffect, useCallback } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Plus, Search, Play, GitBranch, Trash2,
  ExternalLink, X, Loader2
} from 'lucide-react'
import pipelinesApi from '@/api/v2/pipelines'
import type { Pipeline } from '@/api/v2/pipelines'
import { DOMAINS } from '@/types/ontology'

const STATUS_STYLE: Record<string, string> = {
  draft:     'bg-gray-100 text-gray-600 border-gray-200',
  editing:   'bg-blue-50 text-blue-600 border-blue-200',
  running:   'bg-amber-50 text-amber-600 border-amber-200',
  failed:    'bg-red-50 text-red-600 border-red-200',
  published: 'bg-green-50 text-green-600 border-green-200',
}

export default function PipelineListPage() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const importedConnectionId = searchParams.get('source') === 'import' ? searchParams.get('connection_id') : null
  const [pipelines, setPipelines] = useState<Pipeline[]>([])
  const [loading, setLoading] = useState(true)
  const [search, setSearch] = useState('')
  const [filterDomain, setFilterDomain] = useState('')
  const [filterStatus, setFilterStatus] = useState('')

  const [showCreate, setShowCreate] = useState(false)

  const load = useCallback(() => {
    setLoading(true)
    pipelinesApi.list({ search, domain: filterDomain, status: filterStatus })
      .then(res => setPipelines(Array.isArray(res) ? res : []))
      .catch(() => setPipelines([]))
      .finally(() => setLoading(false))
  }, [search, filterDomain, filterStatus])

  useEffect(() => {
    const timer = setTimeout(load, 0)
    return () => clearTimeout(timer)
  }, [search, filterDomain, filterStatus, load])

  const handleDelete = async (pl: Pipeline) => {
    if (!window.confirm(t('pipelines.confirm_delete', { name: pl.name }))) return
    await pipelinesApi.delete(pl.id)
    load()
  }

  const domains = [...new Set(pipelines.map(p => p.domain || t('data.domain_general')).filter(Boolean))]

  const filtered = pipelines.filter(p => {
    if (filterDomain && p.domain !== filterDomain) return false
    if (filterStatus && p.status !== filterStatus) return false
    if (search) {
      const q = search.toLowerCase()
      return p.name.toLowerCase().includes(q) || p.id.toLowerCase().includes(q)
    }
    return true
  })

  return (
    <div className="space-y-4">
      {searchParams.get('source') === 'import' && (
        <div className="rounded-xl border border-blue-200 bg-blue-50 p-4 text-sm text-blue-900">
          <p className="font-medium">{t('pipelines.import_ready_title')}</p>
          <p className="mt-1">{t('pipelines.import_ready_description')}</p>
          {importedConnectionId && <p className="mt-1 text-xs text-blue-700">{t('pipelines.import_ready_connection', { id: importedConnectionId })}</p>}
        </div>
      )}
      {/* Header */}
      <div className="flex justify-between items-center">
        <div>
          <h2 className="text-lg font-semibold">{t('pipelines.list_title')}</h2>
          <p className="text-xs text-gray-400 mt-0.5">{t('pipelines.list_subtitle')}</p>
        </div>
        <button
          onClick={() => setShowCreate(true)}
          className="flex items-center gap-1.5 px-3 py-1.5 bg-black text-white text-sm rounded-lg hover:bg-gray-800"
        >
          <Plus size={14} /> {t('pipelines.new_pipeline')}
        </button>
      </div>

      {/* Filters */}
      <div className="flex gap-3 items-center">
        <div className="relative flex-1 max-w-xs">
          <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
          <input
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder={t('pipelines.ph_search')}
            className="w-full pl-8 pr-3 py-1.5 border rounded-lg text-sm"
          />
          {search && (
            <button onClick={() => setSearch('')} className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-black">
              <X size={12} />
            </button>
          )}
        </div>
        <select
          value={filterDomain}
          onChange={e => setFilterDomain(e.target.value)}
          className="border rounded-lg px-3 py-1.5 text-sm"
        >
          <option value="">{t('pipelines.all_domains')}</option>
          {domains.map(d => <option key={d} value={d}>{d}</option>)}
        </select>
        <select
          value={filterStatus}
          onChange={e => setFilterStatus(e.target.value)}
          className="border rounded-lg px-3 py-1.5 text-sm"
        >
          <option value="">{t('pipelines.all_status')}</option>
          {Object.entries(STATUS_STYLE).map(([k]) => (
            <option key={k} value={k}>{t(`pipelines.status_${k}`)}</option>
          ))}
        </select>
        <button onClick={load} className="text-xs text-gray-500 hover:text-black px-2 py-1">{t('pipelines.reset')}</button>
      </div>

      {/* List */}
      {loading ? (
        <div className="text-gray-400 text-sm p-8 text-center">{t('common.loading')}</div>
      ) : filtered.length === 0 ? (
        <div className="border-2 border-dashed rounded-xl p-12 text-center text-gray-400 space-y-2">
          <GitBranch size={32} className="mx-auto opacity-30" />
          <p className="text-sm font-medium">{search || filterDomain ? t('pipelines.no_match') : t('pipelines.empty')}</p>
          <p className="text-xs">{t('pipelines.empty_hint')}</p>
        </div>
      ) : (
        <div className="border rounded-xl overflow-hidden">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b">
              <tr>
                <th className="text-left px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_id')}</th>
                <th className="text-left px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_name')}</th>
                <th className="text-left px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_domain')}</th>
                <th className="text-left px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_status')}</th>
                <th className="text-left px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_version')}</th>
                <th className="text-left px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_branch')}</th>
                <th className="text-right px-4 py-2.5 font-medium text-gray-600 text-xs">{t('pipelines.col_actions')}</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {filtered.map(pl => (
                <tr key={pl.id} className="hover:bg-gray-50 transition-colors">
                  <td className="px-4 py-3 font-mono text-xs text-gray-400 hover:text-black" title={pl.id}>
                    {pl.id.slice(0, 8)}
                  </td>
                  <td className="px-4 py-3 font-medium">{pl.name}</td>
                  <td className="px-4 py-3 text-xs text-gray-500">{pl.domain || t('data.domain_general')}</td>
                  <td className="px-4 py-3">
                    <span className={`text-xs px-1.5 py-0.5 rounded border ${STATUS_STYLE[pl.status] || STATUS_STYLE.draft}`}>
                      {t(`pipelines.status_${pl.status}`, pl.status)}
                    </span>
                  </td>
                  <td className="px-4 py-3 text-xs text-gray-500">v{pl.version || 1}</td>
                  <td className="px-4 py-3 text-xs text-gray-500 font-mono">{pl.branch || 'main'}</td>
                  <td className="px-4 py-3 text-right">
                    <div className="flex gap-1 justify-end">
                      <button
                        onClick={() => navigate(`/data/pipelines/${pl.id}`)}
                        className="p-1.5 rounded hover:bg-gray-100 text-gray-500 hover:text-black transition-colors"
                        title={t('common.edit')}
                      >
                        <ExternalLink size={14} />
                      </button>
                      <button
                        onClick={() => pipelinesApi.runSync(pl.id).then(load)}
                        className="p-1.5 rounded hover:bg-gray-100 text-gray-500 hover:text-black transition-colors"
                        title={t('pipelines.run_title')}
                      >
                        <Play size={14} />
                      </button>
                      <button
                        onClick={() => handleDelete(pl)}
                        className="p-1.5 rounded hover:bg-red-50 text-gray-400 hover:text-red-500 transition-colors"
                        title={t('common.delete')}
                      >
                        <Trash2 size={14} />
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* Create Modal */}
      {showCreate && (
        <PipelineCreateModal
          onClose={() => setShowCreate(false)}
          onCreated={(pl) => {
            setShowCreate(false)
            navigate(`/data/pipelines/${pl.id}`)
          }}
        />
      )}
    </div>
  )
}

function PipelineCreateModal({
  onClose, onCreated,
}: {
  onClose: () => void
  onCreated: (pl: Pipeline) => void
}) {
  const { t } = useTranslation()
  const [name, setName] = useState('')
  const [domain, setDomain] = useState(DOMAINS[0])
  const [description, setDescription] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const handleCreate = async () => {
    if (!name.trim()) { setError(t('pipelines.name_required_error')); return }
    setSaving(true)
    setError('')
    try {
      const pl = await pipelinesApi.create({
        name: name.trim(),
        domain,
        description,
        definition: { nodes: [], edges: [] },
      })
      onCreated(pl)
    } catch (e: unknown) {
      const err = e as { detail?: string; message?: string }
      setError(err?.detail || err?.message || t('pipelines.create_failed'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50" onClick={onClose}>
      <div className="bg-white rounded-xl shadow-lg p-6 w-[420px]" onClick={e => e.stopPropagation()}>
        <div className="flex justify-between items-center mb-4">
          <h3 className="font-semibold">{t('pipelines.create_title')}</h3>
          <button onClick={onClose} className="text-gray-400 hover:text-black">
            <X size={16} />
          </button>
        </div>
        <div className="space-y-3">
          <div>
            <label className="block text-xs text-gray-500 mb-1">{t('pipelines.name_label')} *</label>
            <input
              value={name}
              onChange={e => setName(e.target.value)}
              className="w-full border rounded-lg px-3 py-2 text-sm"
              placeholder={t('pipelines.name_ph')}
              autoFocus
            />
          </div>
          <div>
            <label className="block text-xs text-gray-500 mb-1">{t('pipelines.domain_label')}</label>
            <select
              value={domain}
              onChange={e => setDomain(e.target.value)}
              className="w-full border rounded-lg px-3 py-2 text-sm"
            >
              {DOMAINS.map(d => <option key={d} value={d}>{d}</option>)}
            </select>
          </div>
          <div>
            <label className="block text-xs text-gray-500 mb-1">{t('pipelines.desc_label')}</label>
            <textarea
              value={description}
              onChange={e => setDescription(e.target.value)}
              className="w-full border rounded-lg px-3 py-2 text-sm"
              rows={3}
              placeholder={t('pipelines.desc_ph')}
            />
          </div>
          {error && <p className="text-red-500 text-xs">{error}</p>}
        </div>
        <div className="flex justify-end gap-3 mt-4">
          <button onClick={onClose} className="px-4 py-2 border rounded-lg text-sm hover:bg-gray-50">
            {t('common.cancel')}
          </button>
          <button
            onClick={handleCreate}
            disabled={saving}
            className="flex items-center gap-1.5 px-4 py-2 bg-black text-white rounded-lg text-sm disabled:opacity-50"
          >
            {saving && <Loader2 size={13} className="animate-spin" />}
            {saving ? t('pipelines.creating') : t('pipelines.create')}
          </button>
        </div>
      </div>
    </div>
  )
}
