/**
 * source-access.spec.ts — 来源显式授权的端到端流程（S0 Packet 4）：
 * admin 新建连接后只有自己看得到；在“访问授权”里给 viewer 角色授予读取后，
 * viewer 能在连接列表里看到它，但看不到授权入口和编辑操作。
 */
import { test, expect, type APIRequestContext } from '@playwright/test'
import { hasApi } from './helpers/availability'
import { AGENT_E2E_ADMIN_PASSWORD, AGENT_E2E_ADMIN_USER, loginAsAdmin } from './helpers/ui'

async function apiToken(request: APIRequestContext, username: string, password: string): Promise<string> {
  const res = await request.post('/api/v1/auth/login', { data: { username, password } })
  expect(res.ok()).toBeTruthy()
  return (await res.json()).data.access_token
}

async function loginAs(page: import('@playwright/test').Page, username: string, password: string) {
  await page.goto('/login')
  await page.locator('input[placeholder="用户名"], input[placeholder="Username"]').first().fill(username)
  await page.locator('input[placeholder="密码"], input[placeholder="Password"]').first().fill(password)
  await page.locator('button[type="submit"]').first().click()
  await page.waitForURL(/\/overview|\/agents/, { timeout: 20_000 })
}

test.describe('Source access grants', () => {
  test.beforeEach(async () => {
    test.skip(!(await hasApi('/api/v2/connections')), 'backend /api/v2/connections not registered yet')
  })

  test('a viewer sees a connection only after its role is granted read', async ({ page, request }) => {
    const suffix = Date.now()
    const connectionName = `授权测试连接-${suffix}`
    const viewer = { username: `e2e-viewer-${suffix}`, password: 'viewer-pass-123' }
    const admin = await apiToken(request, AGENT_E2E_ADMIN_USER, AGENT_E2E_ADMIN_PASSWORD)
    const headers = { Authorization: `Bearer ${admin}` }
    expect((await request.post('/api/v1/users', {
      headers, data: { ...viewer, email: `${viewer.username}@example.com`, role: 'viewer' },
    })).ok()).toBeTruthy()
    expect((await request.post('/api/v2/connections', {
      headers,
      data: { name: connectionName, kind: 'postgres', config: { host: 'localhost', user: 'u', password: 'p', database: 'd' } },
    })).ok()).toBeTruthy()

    const viewerToken = await apiToken(request, viewer.username, viewer.password)
    const before = await request.get('/api/v2/connections', { headers: { Authorization: `Bearer ${viewerToken}` } })
    expect((await before.json()).map((c: { name: string }) => c.name)).not.toContain(connectionName)

    await loginAsAdmin(page)
    await page.goto('/data/pipelines/connections')
    const row = page.locator('div.p-4', { hasText: connectionName }).first()
    await row.getByRole('button', { name: /访问授权|Access/ }).click()
    const dialog = page.locator('div.fixed.inset-0').last()
    await dialog.locator('select').first().selectOption({ value: 'viewer' })
    await dialog.getByRole('button', { name: /添加授权|Add/ }).click()
    await expect(dialog.locator('li', { hasText: /viewer/ })).toBeVisible()

    await page.context().clearCookies()
    await page.evaluate(() => { localStorage.clear(); sessionStorage.clear() })
    await loginAs(page, viewer.username, viewer.password)
    await page.goto('/data/pipelines/connections')
    const visible = page.locator('div.p-4', { hasText: connectionName }).first()
    await expect(visible).toBeVisible()
    await expect(visible.getByRole('button', { name: /访问授权|Access/ })).toHaveCount(0)
    await expect(page.getByRole('button', { name: /新建连接|New Connection/i })).toHaveCount(0)
  })
})
