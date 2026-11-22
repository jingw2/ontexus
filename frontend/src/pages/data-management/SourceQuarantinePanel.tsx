import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { ShieldAlert } from 'lucide-react'
import { usersApi } from '@/api/ontologies'
import sourceAccessApi, { sourceAccessErrorKey, type QuarantinedSource } from '@/api/sourceAccess'
import { useAuthStore } from '@/stores/authStore'

interface UserOption { id: string; username: string; role: string }

/** 管理员的待认领来源清单：升级时被隔离的旧连接 / 文件数据集，认领给同域的 editor 或 admin */
export default function SourceQuarantinePanel() {
  const isAdmin = useAuthStore(s => s.user?.role === 'admin')
  if (!isAdmin) return null
  return <QuarantineList />
}

function QuarantineList() {
  const { t } = useTranslation()
  const [items, setItems] = useState<QuarantinedSource[]>([])
  const [owners, setOwners] = useState<UserOption[]>([])
  const [choice, setChoice] = useState<Record<string, string>>({})
  const [error, setError] = useState('')

  const load = useCallback(() => sourceAccessApi.quarantine()
    .then(rows => setItems(Array.isArray(rows) ? rows : []))
    .catch(err => setError(t(sourceAccessErrorKey(err)))), [t])

  useEffect(() => { load() }, [load])
  useEffect(() => {
    usersApi.list()
      .then(rows => setOwners((Array.isArray(rows) ? rows : []).filter(u => u.role === 'editor' || u.role === 'admin')))
      .catch(() => setOwners([]))
  }, [])

  const handleClaim = async (item: QuarantinedSource) => {
    const owner = choice[item.id] ?? item.suggested_owner_id ?? ''
    if (!owner) return
    setError('')
    try {
      await sourceAccessApi.claim(item, owner)
      await load()
    } catch (err) {
      setError(t(sourceAccessErrorKey(err)))
    }
  }

  if (items.length === 0 && !error) return null
  return (
    <div className="border rounded-xl p-4 bg-amber-50/40">
      <div className="flex items-center gap-2 mb-1">
        <ShieldAlert size={15} className="text-amber-500" />
        <h3 className="font-semibold text-sm">{t('sourceAccess.quarantine_title')}</h3>
      </div>
      <p className="text-xs text-gray-500 mb-3">{t('sourceAccess.quarantine_hint')}</p>
      <ul className="divide-y border rounded-lg bg-white text-sm">
        {items.map(item => (
          <li key={`${item.kind}:${item.id}`} className="p-3 flex flex-wrap items-center gap-3">
            <div className="flex-1 min-w-0">
              <p className="font-medium truncate">{item.name}</p>
              <p className="text-xs text-gray-400">
                {t(`sourceAccess.kind_${item.kind}`)}
                {' · '}{t('sourceAccess.dependents', {
                  datasets: item.dependent_dataset_count, pipelines: item.referencing_pipeline_ids.length,
                })}
              </p>
            </div>
            <label className="text-xs text-gray-500 flex items-center gap-1">
              {t('sourceAccess.claim_to')}
              <select value={choice[item.id] ?? item.suggested_owner_id ?? ''}
                onChange={e => setChoice(c => ({ ...c, [item.id]: e.target.value }))}
                className="border rounded px-2 py-1 text-sm text-gray-800">
                <option value="">—</option>
                {owners.map(u => <option key={u.id} value={u.id}>{u.username}</option>)}
              </select>
            </label>
            <button onClick={() => handleClaim(item)}
              disabled={!(choice[item.id] ?? item.suggested_owner_id)}
              className="px-3 py-1.5 bg-blue-600 text-white rounded-lg text-xs disabled:opacity-50">
              {t('sourceAccess.claim')}
            </button>
          </li>
        ))}
      </ul>
      {error && <p className="text-red-600 text-sm mt-2">{error}</p>}
    </div>
  )
}
