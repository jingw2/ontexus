import { apiClientV2 } from '@/api/client'

export type SourceCapability = 'read' | 'manage'
export type AccessMode = 'inherit' | 'restricted'

export interface SourceTarget {
  kind: 'connection' | 'dataset'
  id: string
  accessMode?: AccessMode
}

export interface SourceGrant {
  id: string
  subject_user_id: string | null
  subject_role: string | null
  capabilities: SourceCapability[]
  revision: number
  status: string
  valid_from: string | null
  valid_until: string | null
}

export interface QuarantinedSource {
  kind: 'connection' | 'dataset'
  id: string
  name: string
  security_domain_id: string | null
  created_by: string | null
  created_by_active: boolean
  created_by_role: string | null
  suggested_owner_id: string | null
  dependent_dataset_count: number
  referencing_pipeline_ids: string[]
}

export interface GrantCreate {
  subject_user_id?: string
  subject_role?: string
  capabilities: SourceCapability[]
  valid_until?: string
}

const targetField = (target: SourceTarget) =>
  target.kind === 'connection' ? { connection_id: target.id } : { dataset_id: target.id }

const sourceAccessApi = {
  listGrants: (target: SourceTarget) =>
    apiClientV2.get<SourceGrant[]>(`/source-access/${target.kind}s/${target.id}/grants`),
  createGrant: (target: SourceTarget, body: GrantCreate) =>
    apiClientV2.post<SourceGrant>('/source-access/grants', { ...targetField(target), ...body }),
  revokeGrant: (grant: SourceGrant) =>
    apiClientV2.post(`/source-access/grants/${grant.id}/revoke`, { base_revision: grant.revision }),
  setAccessMode: (datasetId: string, accessMode: AccessMode) =>
    apiClientV2.put(`/source-access/datasets/${datasetId}/access-mode`, { access_mode: accessMode }),
  quarantine: () => apiClientV2.get<QuarantinedSource[]>('/source-access/quarantine'),
  claim: (source: QuarantinedSource, ownerUserId: string) =>
    apiClientV2.post('/source-access/quarantine/claims', {
      ...targetField({ kind: source.kind, id: source.id }), owner_user_id: ownerUserId,
    }),
}

/** 接口错误码 → i18n key；未知错误码回退到通用失败提示 */
export function sourceAccessErrorKey(err: unknown): string {
  const code = (err as { detail?: unknown })?.detail
  const known = ['LAST_MANAGER', 'GRANT_SLOT_ACTIVE', 'REVISION_CONFLICT', 'GRANT_NOT_ACTIVE', 'NOT_QUARANTINED',
    'SOURCE_CAPABILITY_REQUIRED', 'SOURCE_NOT_FOUND']
  return typeof code === 'string' && known.includes(code) ? `sourceAccess.error_${code}` : 'sourceAccess.error_generic'
}

export default sourceAccessApi
