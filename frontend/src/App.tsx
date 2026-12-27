import { BrowserRouter, Routes, Route, Navigate, useLocation } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { useAuthStore } from '@/stores/authStore'
import { refreshAccessToken, apiClient } from '@/api/client'
import type { User } from '@/types/auth'
import Layout from '@/components/Layout'
import LoginPage from '@/pages/login/LoginPage'
import RegisterPage from '@/pages/register/RegisterPage'
import OverviewPage from '@/pages/overview/OverviewPage'
import SampleReplayPage from '@/pages/overview/SampleReplayPage'
import OntologyListPage from '@/pages/ontologies/list/OntologyListPage'
import { UserScopedOntologyCreateWizard } from '@/pages/ontologies/new/OntologyCreateWizard'
import OntologyDetailPage from '@/pages/ontologies/detail/OntologyDetailPage'
import EntityDetailPage from '@/pages/ontologies/detail/entity/EntityDetailPage'
import LogicDetailPage from '@/pages/ontologies/detail/logic/LogicDetailPage'
import ActionDetailPage from '@/pages/ontologies/detail/action/ActionDetailPage'
import ModelsPage from '@/pages/models/ModelsPage'
import SettingsPage from '@/pages/settings/SettingsPage'
import PipelinesLayout from '@/pages/pipelines/PipelinesLayout'
import PipelineListPage from '@/pages/pipelines/PipelineListPage'
import PipelineBuilderPage from '@/pages/pipelines/builder/PipelineBuilderPage'
import ConnectionsTab from '@/pages/pipelines/connections/ConnectionsTab'
import DatasetsTab from '@/pages/pipelines/datasets/DatasetsTab'
import TransformsTab from '@/pages/pipelines/transforms/TransformsTab'
import CuratedTab from '@/pages/pipelines/curated/CuratedTab'
import DataManagementPage from '@/pages/data-management/DataManagementPage'
import StructuredDataPage from '@/pages/data-management/structured/StructuredDataPage'
import AgentsSectionPage from '@/pages/agents/AgentsSectionPage'
import AgentCreateWizard from '@/pages/agents/new/AgentCreateWizard'
import AgentDetailPage from '@/pages/agents/detail/AgentDetailPage'
import OAuthConsentPage from '@/pages/oauth/OAuthConsentPage'
import RuntimeInvestigationPage from '@/pages/runtime/RuntimeInvestigationPage'
import ActionPlanPage from '@/pages/runtime/ActionPlanPage'
import SandboxPage from '@/pages/runtime/SandboxPage'
import ApprovalQueuePage from '@/pages/runtime/ApprovalQueuePage'
import ReconciliationPage from '@/pages/runtime/ReconciliationPage'
import RefreshOperationsPage from '@/pages/runtime/RefreshOperationsPage'
import RuntimeDelegationGate from '@/pages/runtime/RuntimeDelegationGate'

const qc = new QueryClient({
  defaultOptions: { queries: { retry: 1, staleTime: 30_000 } }
})

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const token = useAuthStore(s => s.token)
  return token ? <Layout>{children}</Layout> : <Navigate to="/login" replace />
}

// I-FRONTEND: admin-only guard for operator surfaces (reconciliation).
function AdminRoute({ children }: { children: React.ReactNode }) {
  const role = useAuthStore(s => s.user?.role)
  if (role !== 'admin') return <Navigate to="/agents" replace />
  return <>{children}</>
}

function EditorRoute({ children }: { children: React.ReactNode }) {
  const role = useAuthStore(s => s.user?.role)
  if (role !== 'editor' && role !== 'admin') return <Navigate to="/overview" replace />
  return <>{children}</>
}

// Back-compat: /admin/approvals moved under the Agent workspace as a tab.
// Preserves ApprovalsPage's own `tab=` sub-tab param (e.g. a bookmarked
// `?tab=mcp` link) while adding the outer `section=approvals` selector.
function ApprovalsRedirect() {
  const location = useLocation()
  const params = new URLSearchParams(location.search)
  params.set('section', 'approvals')
  return <Navigate to={`/agents?${params.toString()}`} replace />
}

// Boot-time session restore: after a reload the in-memory bearer is gone, so
// reacquire it once through the same-origin rotating refresh cookie (F0
// contract) — and re-fetch the profile so role-gated navigation (admin
// surfaces, editor create affordances) survives the reload — before letting
// the route guards decide. Logout revokes that cookie server-side, so a
// cleared session stays logged out.
function SessionRestore({ children }: { children: React.ReactNode }) {
  const token = useAuthStore(s => s.token)
  const user = useAuthStore(s => s.user)
  const setAuth = useAuthStore(s => s.setAuth)
  const [checked, setChecked] = useState(token !== null && user !== null)
  useEffect(() => {
    if (checked) return
    let cancelled = false
    refreshAccessToken().then(newToken => {
      if (cancelled || !newToken) return
      return apiClient.get<User>('/auth/profile').then(profile => {
        if (!cancelled) setAuth(profile, newToken)
      }).catch(() => {})
    }).finally(() => {
      if (!cancelled) setChecked(true)
    })
    return () => {
      cancelled = true
    }
  }, [checked, setAuth])
  if (!checked) {
    return <div className="min-h-screen flex items-center justify-center text-gray-400">…</div>
  }
  return <>{children}</>
}

export default function App() {
  return (
    <QueryClientProvider client={qc}>
      <BrowserRouter>
        <SessionRestore>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/oauth/consent" element={<OAuthConsentPage />} />
          <Route path="/" element={<Navigate to="/overview" replace />} />
          <Route path="/overview" element={<ProtectedRoute><OverviewPage /></ProtectedRoute>} />
          <Route path="/overview/sample" element={<ProtectedRoute><SampleReplayPage /></ProtectedRoute>} />

          {/* ── 数据管理 ── */}
          <Route path="/data" element={<ProtectedRoute><DataManagementPage /></ProtectedRoute>} />
          <Route path="/data/structured" element={<ProtectedRoute><StructuredDataPage /></ProtectedRoute>} />
          <Route path="/data/pipelines" element={<ProtectedRoute><PipelinesLayout /></ProtectedRoute>}>
            <Route index element={<PipelineListPage />} />
            <Route path="connections" element={<ConnectionsTab />} />
            <Route path="datasets" element={<DatasetsTab />} />
            <Route path="transforms" element={<TransformsTab />} />
            <Route path="curated" element={<CuratedTab />} />
          </Route>
          <Route path="/data/pipelines/:pipelineId" element={<ProtectedRoute><PipelineBuilderPage /></ProtectedRoute>} />

          {/* Legacy redirect — keep old /pipelines URLs working */}
          <Route path="/pipelines" element={<Navigate to="/data/pipelines" replace />} />
          <Route path="/pipelines/*" element={<Navigate to="/data/pipelines" replace />} />

          <Route path="/ontologies" element={<ProtectedRoute><OntologyListPage /></ProtectedRoute>} />
          <Route path="/ontologies/new" element={<ProtectedRoute><EditorRoute><UserScopedOntologyCreateWizard /></EditorRoute></ProtectedRoute>} />
          <Route path="/ontologies/:id" element={<ProtectedRoute><OntologyDetailPage /></ProtectedRoute>} />
          <Route path="/ontologies/:id/entities/:eid" element={<ProtectedRoute><EntityDetailPage /></ProtectedRoute>} />
          <Route path="/ontologies/:id/logic/:lid" element={<ProtectedRoute><LogicDetailPage /></ProtectedRoute>} />
          <Route path="/ontologies/:id/actions/:aid" element={<ProtectedRoute><ActionDetailPage /></ProtectedRoute>} />
          <Route path="/models" element={<ProtectedRoute><ModelsPage /></ProtectedRoute>} />
          <Route path="/settings" element={<ProtectedRoute><SettingsPage /></ProtectedRoute>} />

          {/* ── Agent workspace: management/approvals/tool-connections tabs (I-FRONTEND registration) ── */}
          <Route path="/agents" element={<ProtectedRoute><AgentsSectionPage /></ProtectedRoute>} />
          <Route path="/agents/new" element={<ProtectedRoute><AgentCreateWizard /></ProtectedRoute>} />
          <Route path="/agents/:id" element={<ProtectedRoute><AgentDetailPage /></ProtectedRoute>} />
          {/* Back-compat redirects: 审批/工具连接 moved from standalone /admin/* pages into Agent tabs */}
          <Route path="/admin/approvals" element={<ApprovalsRedirect />} />
          <Route path="/admin/tool-connections" element={<Navigate to="/agents?section=tool-connections" replace />} />
          <Route path="/admin/agent-reconciliations" element={<Navigate to="/agents?section=approvals&tab=reconciliation" replace />} />
          <Route path="/mcp/write-requests" element={<Navigate to="/agents?section=approvals&tab=mcp" replace />} />

          {/* ── Runtime governance + refresh operator surfaces (Task 27) ── */}
          <Route path="/runtime/refresh/:sourceId" element={<ProtectedRoute><RefreshOperationsPage /></ProtectedRoute>} />
          <Route path="/runtime/investigate" element={<ProtectedRoute><RuntimeDelegationGate><RuntimeInvestigationPage /></RuntimeDelegationGate></ProtectedRoute>} />
          <Route path="/runtime/action-plans/:planId" element={<ProtectedRoute><RuntimeDelegationGate><ActionPlanPage /></RuntimeDelegationGate></ProtectedRoute>} />
          <Route path="/runtime/sandbox/:planId" element={<ProtectedRoute><RuntimeDelegationGate><SandboxPage /></RuntimeDelegationGate></ProtectedRoute>} />
          <Route path="/runtime/approvals" element={<ProtectedRoute><RuntimeDelegationGate><ApprovalQueuePage /></RuntimeDelegationGate></ProtectedRoute>} />
          <Route path="/runtime/reconciliation/:reconciliationId" element={<ProtectedRoute><AdminRoute><RuntimeDelegationGate><ReconciliationPage /></RuntimeDelegationGate></AdminRoute></ProtectedRoute>} />
        </Routes>
        </SessionRestore>
      </BrowserRouter>
    </QueryClientProvider>
  )
}
