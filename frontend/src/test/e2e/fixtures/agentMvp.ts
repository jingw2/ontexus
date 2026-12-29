/**
 * agentMvp.ts — I-FRONTEND disposable MVP fixture seeder.
 *
 * Runs against a disposable PostgreSQL + the pinned API: seeds the admin
 * login (the backend bootstrap seeds the first admin), creates one governed
 * Agent via the API, and inserts the admin's `run` grant + a session directly
 * through psql so the application E2E specs have data to drive. All values
 * are env-driven; seed failures fail the E2E harness.
 *
 * Run: AGENT_E2E_DB_URL=... AGENT_E2E_API_BASE=... \
 *        node --experimental-strip-types frontend/src/test/e2e/fixtures/agentMvp.ts
 */
import { execFileSync } from 'node:child_process'

const API_BASE = process.env.AGENT_E2E_API_BASE || 'http://localhost:8000'
const DB_URL = process.env.AGENT_E2E_DB_URL || ''
const ADMIN_USER = process.env.AGENT_E2E_ADMIN_USER || 'admin'
const ADMIN_PASSWORD = process.env.AGENT_E2E_ADMIN_PASSWORD || 'admin123'

async function login(): Promise<{ access_token: string; user_id: string }> {
  const res = await fetch(`${API_BASE}/api/v1/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username: ADMIN_USER, password: ADMIN_PASSWORD }),
  })
  if (!res.ok) throw new Error(`login failed: ${res.status} ${await res.text()}`)
  const body = (await res.json()) as { data?: { access_token?: string; user?: { id?: string } } }
  const token = body?.data?.access_token
  if (!token) throw new Error('login response missing token')
  // the backend returns only the bearer; the JWT `sub` claim is the user id
  const payload = JSON.parse(Buffer.from(token.split('.')[1] ?? '', 'base64url').toString('utf8')) as {
    sub?: string
  }
  const userId = body?.data?.user?.id ?? payload.sub
  if (!userId) throw new Error('login response missing user id')
  return { access_token: token, user_id: userId }
}

async function createAgent(token: string, modelConfigId: string): Promise<string> {
  const res = await fetch(`${API_BASE}/api/v1/agents`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
      'Idempotency-Key': `agent-mvp-fixture-${Date.now()}`,
    },
    body: JSON.stringify({
      name: 'MVP Fixture Agent',
      description: 'seeded by agentMvp.ts',
      default_model_config_version_id: modelConfigId,
      default_model_name: 'gpt-4o-mini',
      system_prompt: 'You are a fixture agent.',
    }),
  })
  if (!res.ok) {
    const text = await res.text()
    if (res.status === 409 && text.includes('IDEMPOTENCY')) {
      // a previous seed created it under this key with a different body:
      // locate the fixture agent instead of failing
      const list = await fetch(`${API_BASE}/api/v1/agents`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      const body = (await list.json()) as { data?: { items?: Array<{ agent_id?: string; id?: string; name?: string }> } }
      const found = (body?.data?.items ?? []).find(a => a.name === 'MVP Fixture Agent')
      if (found?.agent_id ?? found?.id) return found?.agent_id ?? found?.id ?? ''
    }
    throw new Error(`create agent failed: ${res.status} ${text}`)
  }
  const body = (await res.json()) as { data?: { agent_id?: string; id?: string } }
  const agentId = body?.data?.agent_id ?? body?.data?.id
  if (!agentId) throw new Error('create agent response missing id')
  return agentId
}

async function seedOntology(token: string): Promise<void> {
  const name = 'MVP Fixture Ontology'
  const res = await fetch(`${API_BASE}/api/v1/ontologies`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    },
    body: JSON.stringify({
      name,
      domain: '供应链',
      description: 'seeded by agentMvp.ts',
      build_mode: 'simple_llm',
    }),
  })
  if (res.ok) return
  if (res.status === 409) {
    const list = await fetch(`${API_BASE}/api/v1/ontologies?page_size=1000`, {
      headers: { Authorization: `Bearer ${token}` },
    })
    if (!list.ok) throw new Error(`list fixture ontologies failed: ${list.status} ${await list.text()}`)
    const body = (await list.json()) as { data?: { items?: Array<{ name?: string }> } }
    if ((body?.data?.items ?? []).some(item => item.name === name)) return
  }
  throw new Error(`create fixture ontology failed: ${res.status} ${await res.text()}`)
}

function psql(sql: string): void {
  execFileSync('psql', ['-d', DB_URL, '-v', 'ON_ERROR_STOP=1', '-c', sql], {
    stdio: 'pipe',
  })
}

function psqlValue(sql: string): string {
  return execFileSync('psql', ['-d', DB_URL, '-v', 'ON_ERROR_STOP=1', '-At', '-c', sql], {
    encoding: 'utf8',
  }).trim()
}

/** Seed one active model config + immutable behavior version (psql). */
function seedModelConfig(userId: string): string {
  const modelConfigId = '00000000-0000-0000-0000-00000000c001'
  const versionId = '00000000-0000-0000-0000-00000000c002'
  // config first (version FK references it), then the version, then activate
  psql(
    `INSERT INTO model_configs (id, name, config_type, provider, models, options, created_by, created_at, updated_at, status)
     VALUES ('${modelConfigId}', 'fixture-gpt-4o-mini', 'llm', 'openai', '["gpt-4o-mini"]'::json, '{}'::json,
             '${userId}', now(), now(), 'active')
     ON CONFLICT (id) DO NOTHING;`
  )
  psql(
    `INSERT INTO model_config_versions (id, model_config_id, version_no, provider, options, behavior_hash, model_contract, created_by)
     VALUES ('${versionId}', '${modelConfigId}', 1, 'openai',
             '{"model":"gpt-4o-mini"}'::json, '${'b'.repeat(64)}',
             '[{"provider_model_revision":"gpt-4o-mini","tokenizer_family":null,"tokenizer_revision":null,"verified_context_window_tokens":null,"verified_maximum_output_tokens":null,"provider_contract_revision":null,"provider_contract_hash":null}]'::json,
             '${userId}')
     ON CONFLICT (id) DO NOTHING;`
  )
  psql(
    `UPDATE model_configs SET active_version_id = '${versionId}' WHERE id = '${modelConfigId}';`
  )
  return modelConfigId
}

/** Seed the persisted source state consumed by runtime-governance E2E. */
function seedRefreshGovernance(userId: string): void {
  if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(userId)) {
    throw new Error(`refusing fixture SQL for invalid user id: ${userId}`)
  }
  psql(
    `INSERT INTO v2_connections
       (id, name, kind, config, status, created_by, refresh_policy, cursor_contract, security_domain_id, lifecycle_state, created_at, updated_at)
     SELECT 'source-acme-erp', 'MVP Fixture ERP', 'postgres',
            '{"resource":"acme_erp_rows","refresh_policy":"batch","cursor_contract":"watermark_primary_key"}'::json,
            'active', '${userId}', 'batch', 'watermark_primary_key', security_domain_id, 'active', now(), now()
       FROM users WHERE id = '${userId}'
     ON CONFLICT (id) DO NOTHING;`
  )
  if (psqlValue(
    `SELECT CASE WHEN created_by = '${userId}' AND status = 'active'
       AND refresh_policy = 'batch' AND cursor_contract = 'watermark_primary_key'
       AND lifecycle_state = 'active' AND config->>'resource' = 'acme_erp_rows'
       THEN 'ok' ELSE 'invalid' END
       FROM v2_connections WHERE id = 'source-acme-erp';`
  ) !== 'ok') {
    throw new Error('fixture source-acme-erp is missing or has incompatible existing state')
  }
  psql(
    `INSERT INTO source_access_grants
       (id, connection_id, subject_user_id, security_domain_id, capabilities, revision, status, created_by, slot_key)
     SELECT '00000000-0000-0000-0000-00000000a001', 'source-acme-erp', '${userId}', security_domain_id,
            '["read","manage"]'::jsonb, 1, 'active', '${userId}', 'c:source-acme-erp:u:${userId}'
       FROM users WHERE id = '${userId}'
     ON CONFLICT (slot_key) DO NOTHING;`
  )
  if (psqlValue(
    `SELECT CASE WHEN connection_id = 'source-acme-erp' AND subject_user_id = '${userId}'
       AND status = 'active' AND capabilities @> '["read", "manage"]'::jsonb
       AND capabilities <@ '["read", "manage"]'::jsonb THEN 'ok' ELSE 'invalid' END
       FROM source_access_grants WHERE slot_key = 'c:source-acme-erp:u:${userId}';`
  ) !== 'ok') {
    throw new Error('fixture source grant is missing or has incompatible existing state')
  }
  psql(
    `INSERT INTO refresh_runs
       (id, source_id, resource, policy, trigger, config_version, cursor_contract, status, dispatch_state,
        lag_seconds, duplicate_count, late_count, retry_count, idempotency_key, fencing_token,
        cursor_before, cursor_after, terminal_at)
     VALUES
       ('run-acme-000104', 'source-acme-erp', 'acme_erp_rows', 'batch', 'fixture', 3,
        'watermark_primary_key', 'succeeded', 'dispatched', 42, 0, 0, 0,
        'fixture:source-acme-erp:acme_erp_rows:3', 0,
        '{"primary_key":"row-acme-000041","watermark":"2026-08-25T22:59:00Z"}'::json,
        '{"primary_key":"row-acme-000042","watermark":"2026-08-25T23:00:00Z"}'::json,
        now())
     ON CONFLICT DO NOTHING;`
  )
  if (psqlValue(
    `SELECT CASE WHEN source_id = 'source-acme-erp' AND resource = 'acme_erp_rows'
       AND config_version = 3 AND status = 'succeeded' AND dispatch_state = 'dispatched'
       AND lag_seconds = 42 AND cursor_after->>'primary_key' = 'row-acme-000042'
       THEN 'ok' ELSE 'invalid' END
       FROM refresh_runs WHERE id = 'run-acme-000104';`
  ) !== 'ok') {
    throw new Error('fixture refresh run is missing or has incompatible existing state')
  }
  psql(
    `INSERT INTO refresh_source_states
       (id, source_id, resource, cursor_contract, cursor, config_version, configuration,
        fencing_token, last_successful_run_id)
     VALUES
       ('state-acme-erp', 'source-acme-erp', 'acme_erp_rows', 'watermark_primary_key',
        '{"source_id":"source-acme-erp","resource":"acme_erp_rows","primary_key":"row-acme-000042","watermark":"2026-08-25T23:00:00Z","observed_at":"2026-08-25T23:00:00Z"}'::json,
        3, '{"refresh_policy":"batch","cursor_contract":"watermark_primary_key"}'::json,
        0, 'run-acme-000104')
     ON CONFLICT DO NOTHING;`
  )
  if (psqlValue(
    `SELECT CASE WHEN source_id = 'source-acme-erp' AND resource = 'acme_erp_rows'
       AND config_version = 3 AND cursor->>'primary_key' = 'row-acme-000042'
       AND last_successful_run_id = 'run-acme-000104' THEN 'ok' ELSE 'invalid' END
       FROM refresh_source_states WHERE source_id = 'source-acme-erp' AND resource = 'acme_erp_rows';`
  ) !== 'ok') {
    throw new Error('fixture refresh source state is missing or has incompatible existing state')
  }
  psql(
    `INSERT INTO refresh_schedules
       (id, target_type, target_id, cron_expression, timezone, excluded_dates, sla_seconds,
        retry_policy, backfill_window_seconds, max_pending_runs, enabled, next_due_at)
     VALUES
       ('schedule-acme-erp', 'source', 'source-acme-erp', '0 2 * * *', 'Asia/Shanghai',
        '[]'::json, 300, '{}'::json, 0, 1, true, now() + interval '1 day')
     ON CONFLICT DO NOTHING;`
  )
  if (psqlValue(
    `SELECT CASE WHEN target_type = 'source' AND target_id = 'source-acme-erp'
       AND cron_expression = '0 2 * * *' AND timezone = 'Asia/Shanghai'
       AND sla_seconds = 300 AND enabled IS TRUE THEN 'ok' ELSE 'invalid' END
       FROM refresh_schedules WHERE target_type = 'source' AND target_id = 'source-acme-erp';`
  ) !== 'ok') {
    throw new Error('fixture refresh schedule is missing or has incompatible existing state')
  }
}

async function main(): Promise<void> {
  if (!DB_URL) throw new Error('AGENT_E2E_DB_URL is required')
  const { access_token, user_id } = await login()
  seedModelConfig(user_id)
  await seedOntology(access_token)
  seedRefreshGovernance(user_id)
  // default_model_config_version_id is the ACTIVE model behavior VERSION id
  const agentId = await createAgent(access_token, '00000000-0000-0000-0000-00000000c002')

  // run grant so the seeded session/turn flows are authorized (session owner)
  psql(
    `INSERT INTO agent_access_grants (id, agent_id, user_id, capabilities, revision, status, created_by)
     SELECT gen_random_uuid(), '${agentId}', '${user_id}', '["run","view_config"]'::json, 1, 'active', '${user_id}'
     WHERE NOT EXISTS (
       SELECT 1 FROM agent_access_grants WHERE agent_id = '${agentId}' AND user_id = '${user_id}'
     );`
  )
  psql(
    `INSERT INTO agent_sessions (id, agent_id, owner_user_id, status, created_at, updated_at)
     SELECT gen_random_uuid(), '${agentId}', '${user_id}', 'active', now(), now()
     WHERE NOT EXISTS (SELECT 1 FROM agent_sessions WHERE agent_id = '${agentId}' AND owner_user_id = '${user_id}');`
  )
  console.log(`[agentMvp] seeded agent ${agentId} with run grant for ${user_id}`)
}

main().catch(err => {
  console.error(`[agentMvp] seeding failed: ${err instanceof Error ? err.message : String(err)}`)
  process.exit(1)
})
