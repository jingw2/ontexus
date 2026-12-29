/**
 * ui.ts — I-FRONTEND e2e helpers: UI login (F0 in-memory bearer) + agent row
 * navigation.  The access token lives only in Zustand memory, so E2E auth is
 * a real UI login (cookie-based refresh, single-use per family).
 *
 * The login endpoint is slowapi-limited (5/minute per IP): genuine UI logins
 * are paced ~13s apart and retried with backoff on 429. Ordinary protected
 * page checks reuse only the rotating refresh-cookie family in this worker;
 * each fresh browser context still performs the real `/auth/refresh` flow.
 */
import type { Cookie, Page } from '@playwright/test'

export const AGENT_E2E_ADMIN_USER = process.env.AGENT_E2E_ADMIN_USER || 'admin'
export const AGENT_E2E_ADMIN_PASSWORD = process.env.AGENT_E2E_ADMIN_PASSWORD || 'admin123'

const AUTH_COOKIE_NAMES = new Set(['ontexus_refresh', 'csrf_token'])
const REUSE_LOGIN_BY_DEFAULT = process.env.AGENT_E2E_REUSE_LOGIN === '1'
let _lastLoginAt = 0
let _cachedAuthCookies: Cookie[] | null = null
const _trackedPages = new WeakSet<Page>()

export type LoginOptions = { reuseSession?: boolean }

async function cacheAuthCookies(page: Page): Promise<void> {
  const cookies = (await page.context().cookies()).filter(cookie => AUTH_COOKIE_NAMES.has(cookie.name))
  if (cookies.length) _cachedAuthCookies = cookies
}

function trackAuthRefresh(page: Page): void {
  if (_trackedPages.has(page)) return
  _trackedPages.add(page)
  page.on('requestfinished', request => {
    const url = new URL(request.url())
    if (url.pathname === '/api/v1/auth/refresh' && request.method() === 'POST') {
      void cacheAuthCookies(page).catch(() => {})
    }
  })
}

async function restoreAuthSession(page: Page): Promise<boolean> {
  if (!_cachedAuthCookies?.length) return false
  await page.context().addCookies(_cachedAuthCookies)
  try {
    const refresh = page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.pathname === '/api/v1/auth/refresh' && response.request().method() === 'POST'
    }, { timeout: 10_000 })
    const profile = page.waitForResponse(response => {
      const url = new URL(response.url())
      return url.pathname === '/api/v1/auth/profile' && response.request().method() === 'GET'
    }, { timeout: 10_000 }).catch(() => null)
    await page.goto('/overview')
    const refreshResponse = await refresh
    if (!refreshResponse.ok()) throw new Error(`refresh failed: ${refreshResponse.status()}`)
    const profileResponse = await profile.catch(() => null)
    if (!profileResponse?.ok()) throw new Error('profile refresh failed')
    if (/\/login(?:$|[?#])/.test(page.url())) throw new Error('refresh redirected to login')
    trackAuthRefresh(page)
    await cacheAuthCookies(page)
    return true
  } catch {
    await page.context().clearCookies()
    return false
  }
}

export async function loginAsAdmin(page: Page, options: LoginOptions = {}): Promise<void> {
  const reuseSession = options.reuseSession ?? REUSE_LOGIN_BY_DEFAULT
  if (reuseSession && await restoreAuthSession(page)) return

  const elapsed = Date.now() - _lastLoginAt
  if (_lastLoginAt !== 0 && elapsed < 13_000) {
    await page.waitForTimeout(13_000 - elapsed)
  }
  for (let attempt = 0; attempt < 5; attempt++) {
    if (attempt > 0) await page.waitForTimeout(20_000 + attempt * 15_000)
    await page.goto('/login')
    await page.locator('input[placeholder="用户名"], input[placeholder="Username"]').first().fill(AGENT_E2E_ADMIN_USER)
    await page.locator('input[placeholder="密码"], input[placeholder="Password"]').first().fill(AGENT_E2E_ADMIN_PASSWORD)
    await page.locator('button[type="submit"], button:has-text("登录"), button:has-text("Login")').first().click()
    try {
      await page.waitForURL(/\/overview|\/agents/, { timeout: 20_000 })
      _lastLoginAt = Date.now()
      if (reuseSession) {
        trackAuthRefresh(page)
        await cacheAuthCookies(page)
      }
      return
    } catch {
      // still on /login — likely rate-limited; retry after a longer backoff
    }
  }
  throw new Error(`loginAsAdmin failed after retries (URL ${page.url()})`)
}

/** Open the first agent row from /agents; returns false when none exists. */
export async function openFirstAgent(page: Page): Promise<boolean> {
  await page.goto('/agents')
  const name = page.locator('tbody tr button').first()
  try {
    await name.waitFor({ state: 'visible', timeout: 15_000 })
  } catch {
    return false
  }
  await name.click()
  await page.waitForURL(/\/agents\/[^/]+$/, { timeout: 30_000 })
  return true
}
