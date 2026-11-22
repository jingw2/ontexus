import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Shield, X } from 'lucide-react'
import { usersApi } from '@/api/ontologies'
import sourceAccessApi, {
  sourceAccessErrorKey, type AccessMode, type SourceCapability, type SourceGrant, type SourceTarget,
} from '@/api/sourceAccess'

const ROLES = ['viewer', 'editor', 'admin']

interface UserOption { id: string; username: string; role: string }

interface Props {
  target: SourceTarget
  onClose: () => void
}

/** 连接 / Dataset 的显式授权管理（只有 manage 能力的人能打开，见 SourceAccessButton） */
export default function SourceAccessDialog({ target, onClose }: Props) {
  const { t } = useTranslation()
  const [grants, setGrants] = useState<SourceGrant[]>([])
  const [users, setUsers] = useState<UserOption[]>([])
  const [subject, setSubject] = useState('')
  const [capabilities, setCapabilities] = useState<SourceCapability[]>(['read'])
  const [validUntil, setValidUntil] = useState('')
  const [accessMode, setAccessMode] = useState<AccessMode | undefined>(target.accessMode)
  const [error, setError] = useState('')

  const { kind, id } = target
  const load = useCallback(() => sourceAccessApi.listGrants({ kind, id })
    .then(rows => setGrants(Array.isArray(rows) ? rows.filter(g => g.status === 'active') : []))
    .catch(err => setError(t(sourceAccessErrorKey(err)))), [kind, id, t])

  useEffect(() => { load() }, [load])
  // 用户列表只有管理员能读；读不到时只能按角色授权
  useEffect(() => {
    usersApi.list().then(rows => setUsers(Array.isArray(rows) ? rows : [])).catch(() => setUsers([]))
  }, [])

  const run = async (action: () => Promise<unknown>) => {
    setError('')
    try {
      await action()
      await load()
    } catch (err) {
      setError(t(sourceAccessErrorKey(err)))
    }
  }

  const handleAdd = () => {
    if (!subject) return
    const [type, value] = subject.split(':')
    run(() => sourceAccessApi.createGrant(target, {
      ...(type === 'user' ? { subject_user_id: value } : { subject_role: type }),
      capabilities,
      ...(validUntil ? { valid_until: new Date(validUntil).toISOString() } : {}),
    }))
  }

  const handleMode = (mode: AccessMode) => run(async () => {
    await sourceAccessApi.setAccessMode(target.id, mode)
    setAccessMode(mode)
  })

  const subjectLabel = (g: SourceGrant) => g.subject_role
    ? t('sourceAccess.subject_role', { role: g.subject_role })
    : t('sourceAccess.subject_user', { user: users.find(u => u.id === g.subject_user_id)?.username ?? g.subject_user_id })

  return (
    <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50">
      <div className="bg-white rounded-lg shadow-lg p-6 w-[32rem] max-w-[calc(100vw-2rem)]">
        <div className="flex items-center justify-between mb-4">
          <h3 className="font-semibold text-lg">{t('sourceAccess.title')}</h3>
          <button onClick={onClose} aria-label={t('common.cancel')} className="text-gray-400 hover:text-gray-600">
            <X size={16} />
          </button>
        </div>

        {target.kind === 'dataset' && (
          <fieldset className="mb-4 text-sm">
            <legend className="text-xs text-gray-500 mb-1">{t('sourceAccess.access_mode')}</legend>
            {(['inherit', 'restricted'] as AccessMode[]).map(mode => (
              <label key={mode} className="mr-4 inline-flex items-center gap-1">
                <input type="radio" name="access-mode" checked={accessMode === mode} onChange={() => handleMode(mode)} />
                {t(`sourceAccess.mode_${mode}`)}
              </label>
            ))}
          </fieldset>
        )}

        <ul className="divide-y border rounded-lg mb-4 text-sm">
          {grants.length === 0 && <li className="p-3 text-gray-400">{t('sourceAccess.no_grants')}</li>}
          {grants.map(g => (
            <li key={g.id} className="p-3 flex items-center gap-3">
              <span className="flex-1">{subjectLabel(g)}</span>
              <span className="text-xs text-gray-500">
                {g.capabilities.map(c => t(`sourceAccess.cap_${c}`)).join(' / ')}
              </span>
              {g.valid_until && (
                <span className="text-xs text-gray-400">{t('sourceAccess.until', { date: g.valid_until.slice(0, 10) })}</span>
              )}
              <button onClick={() => run(() => sourceAccessApi.revokeGrant(g))}
                className="text-xs text-gray-400 hover:text-red-500">
                {t('sourceAccess.revoke')}
              </button>
            </li>
          ))}
        </ul>

        <div className="flex flex-wrap items-end gap-2 text-sm">
          <label className="flex flex-col text-xs text-gray-500">
            {t('sourceAccess.subject')}
            <select value={subject} onChange={e => setSubject(e.target.value)} className="border rounded px-2 py-1 text-sm text-gray-800">
              <option value="">—</option>
              {ROLES.map(role => <option key={role} value={role}>{t('sourceAccess.subject_role', { role })}</option>)}
              {users.map(u => <option key={u.id} value={`user:${u.id}`}>{t('sourceAccess.subject_user', { user: u.username })}</option>)}
            </select>
          </label>
          <label className="flex flex-col text-xs text-gray-500">
            {t('sourceAccess.capabilities')}
            <select value={capabilities.join(',')} onChange={e => setCapabilities(e.target.value.split(',') as SourceCapability[])}
              className="border rounded px-2 py-1 text-sm text-gray-800">
              <option value="read">{t('sourceAccess.cap_read')}</option>
              <option value="read,manage">{t('sourceAccess.cap_read')} / {t('sourceAccess.cap_manage')}</option>
            </select>
          </label>
          <label className="flex flex-col text-xs text-gray-500">
            {t('sourceAccess.valid_until')}
            <input type="date" value={validUntil} onChange={e => setValidUntil(e.target.value)}
              className="border rounded px-2 py-1 text-sm text-gray-800" />
          </label>
          <button onClick={handleAdd} disabled={!subject}
            className="px-3 py-1.5 bg-blue-600 text-white rounded-lg text-sm disabled:opacity-50">
            {t('sourceAccess.add')}
          </button>
        </div>
        {error && <p className="text-red-600 text-sm mt-3">{error}</p>}
      </div>
    </div>
  )
}

/** 只有 grants 列表读得到（即对该来源有 manage）时才显示入口；403 / 404 时不渲染 */
export function SourceAccessButton({ target }: { target: SourceTarget }) {
  const { t } = useTranslation()
  const [allowed, setAllowed] = useState(false)
  const [open, setOpen] = useState(false)

  const { kind, id } = target
  useEffect(() => {
    let active = true
    sourceAccessApi.listGrants({ kind, id }).then(() => { if (active) setAllowed(true) }).catch(() => {})
    return () => { active = false }
  }, [kind, id])

  if (!allowed) return null
  return (
    <>
      <button onClick={e => { e.stopPropagation(); setOpen(true) }}
        className="flex items-center gap-1 text-xs px-2.5 py-1.5 border rounded-lg hover:bg-gray-50 transition-colors">
        <Shield size={11} />
        {t('sourceAccess.entry')}
      </button>
      {open && <SourceAccessDialog target={target} onClose={() => setOpen(false)} />}
    </>
  )
}
