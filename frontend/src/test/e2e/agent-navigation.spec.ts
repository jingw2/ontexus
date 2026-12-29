/**
 * agent-navigation.spec.ts — plan FE-01 (navigation/list) + the I-FRONTEND
 * red contract.  Self-skips functional scenarios until /api/v1/agents is
 * registered in the live backend OpenAPI.
 */
import { test, expect } from '@playwright/test'
import { existsSync, readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { hasApi } from './helpers/availability'
import { loginAsAdmin } from './helpers/ui'

const HERE = fileURLToPath(new URL('.', import.meta.url))
const FRONTEND = resolve(HERE, '..', '..', '..')

test('I-FRONTEND red contract', () => {
  const failures: string[] = []
  const read = (p: string) => readFileSync(resolve(FRONTEND, p), 'utf8')

  const app = read('src/App.tsx')
  for (const route of ['/agents', '/agents/new', '/agents/:id', '/admin/approvals', '/admin/agent-reconciliations', '/mcp/write-requests']) {
    if (!app.includes(`path="${route}"`)) failures.push(`App.tsx missing route ${route}`)
  }
  if (!app.includes('section=approvals')) failures.push('App.tsx missing merged Approvals redirect wiring')

  // 和解操作 + MCP 待审批 are merged into one admin-only Approvals page (ApprovalsPage.tsx),
  // not two separate sidebar entries — check the merge, not the pre-merge shape.
  const agentsSection = read('src/pages/agents/AgentsSectionPage.tsx')
  if (!agentsSection.includes('ApprovalsPage')) failures.push('AgentsSectionPage.tsx missing merged Approvals page wiring')
  const approvalsPage = read('src/pages/admin/ApprovalsPage.tsx')
  if (!approvalsPage.includes('AgentReconciliationPage')) failures.push('ApprovalsPage.tsx missing reconciliation tab wiring')
  if (!approvalsPage.includes('McpWriteRequestsPage')) failures.push('ApprovalsPage.tsx missing MCP write-requests tab wiring')

  const layout = read('src/components/Layout.tsx')
  if (!layout.includes("nav.agents")) failures.push('Layout.tsx missing Agent sidebar entry')

  for (const locale of ['en', 'zh']) {
    const i18n = read(`src/i18n/${locale}.json`)
    if (!i18n.includes('"agents"')) failures.push(`i18n/${locale}.json missing nav.agents`)
  }

  for (const p of ['scripts/run_agent_e2e.sh', 'frontend/src/test/e2e/fixtures/agentMvp.ts']) {
    if (!existsSync(resolve(FRONTEND, '..', p))) failures.push(`missing ${p}`)
  }
  if (failures.length) throw new Error('RED_I_FRONTEND: ' + failures.join('; '))
})

test('agents route, bilingual sidebar entry, server-filtered list shell', async ({ page }) => {
  test.skip(!(await hasApi('/api/v1/agents')), 'backend /api/v1/agents not registered yet')

  await loginAsAdmin(page)
  // bilingual sidebar entry (Chinese UI is the default locale)
  await expect(page.locator('text=智能体').first().or(page.locator('text=Agent').first())).toBeVisible()
  await page.goto('/agents')
  await expect(page).toHaveURL(/\/agents$/)
  await expect(
    page.locator('button:has-text("新建智能体")').first()
      .or(page.locator('button:has-text("New Agent")').first()),
  ).toBeVisible()
  await expect(page.locator('th', { hasText: 'ID' }).first()).toBeVisible()

  // Approvals live under the Agent workspace. Exercise both tab surfaces and
  // the legacy URLs so route consolidation does not silently strand bookmarks.
  await page.goto('/admin/approvals?tab=reconciliation')
  await expect(page).toHaveURL(/\/agents\?tab=reconciliation&section=approvals$/)
  await expect(page.getByTestId('approvals-page')).toBeVisible()
  await expect(page.getByTestId('approvals-tab-reconciliation')).toBeVisible()
  await expect(page.getByTestId('approvals-tab-mcp')).toBeVisible()
  await expect(page.locator('[data-testid="agent-reconciliation-page"], [data-testid="reconciliation-loading"], [data-testid="reconciliation-error"]').first()).toBeVisible()

  await page.getByTestId('approvals-tab-mcp').click()
  await expect(page.locator('[data-testid="mcp-write-requests-page"], [data-testid="mcp-write-requests-loading"], [data-testid="mcp-write-requests-error"]').first()).toBeVisible()

  await page.goto('/admin/agent-reconciliations')
  await expect(page).toHaveURL(/\/agents\?section=approvals&tab=reconciliation$/)
  await expect(page.getByTestId('approvals-tab-reconciliation')).toBeVisible()

  await page.goto('/mcp/write-requests')
  await expect(page).toHaveURL(/\/agents\?section=approvals&tab=mcp$/)
  await expect(page.getByTestId('approvals-tab-mcp')).toBeVisible()
})
