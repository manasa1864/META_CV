export type Mode = 'auto' | 'conservative' | 'balanced' | 'aggressive'
export type StepStatus = 'running' | 'ok' | 'warn' | 'fail' | 'info'
export type HType = 'factual' | 'reasoning' | 'consistency'

export type Step = {
  type: 'step'
  id: string
  stage: string
  title: string
  detail: string
  status: StepStatus
}

export type Caught = {
  type: HType
  risk?: string
  origin_tier?: string
  action: 'corrected' | 'dropped' | 'flagged'
  detail: string
}

/** One node of the verified path: a graph claim (factual / consistency) or a solution step (reasoning). */
export type PathItem = {
  kind?: 'claim' | 'answer'
  subject?: string
  relation?: string
  object?: string
  status?: 'accepted' | 'rejected' | 'unverified' | 'skipped'
  source?: string | null
  reason?: string
  text?: string
  expression?: string
  result?: string
  question?: string
  final_answer?: string
}

export type RecordLine = { kind: string; by: 'code' | 'model'; text: string }

export type Stopped = { reason: string; detail: string }

export type Final = {
  type: 'final'
  turn_id: number
  hallucination_type: HType
  risks?: { label: string; weight: number }[]
  classifier?: 'llm' | 'fallback' | null
  tier: HType
  plan?: string[]
  mode: Mode | null
  confidence: 'high' | 'medium' | 'low'
  from_cache: boolean
  reused_state: { question: string; similarity: number } | null
  standalone: string | null
  caught: Caught[]
  withheld: number
  stopped?: Stopped | null
  memory_summary?: boolean // the answer is what the model remembers, not verified against any source
  degraded?: string | null
  verified_only?: boolean
  tokens: { prompt: number; completion: number; total: number; calls: number; saved: number; graph_calls?: number }
  router: { scores: Record<string, number>; learned: boolean; evidence: number; frozen?: boolean } | null
  compression?: {
    mode: 'exact_repeat' | 'state_answer' | 'template' | 'similar_state' | null
    prompt_trim: boolean
    context?: { facts_kept?: number; facts_cut?: number; redrafted?: boolean; redraft_reason?: string; history_expanded?: boolean }
  }
  premises?: PathItem[]
  path: PathItem[]
  // why this answer, written by code from the checks: 'code' = a deterministic check decided, 'model' = a model's judgment
  record?: RecordLine[]
  // instruction-like patterns in the question, private-data kinds, facts left out for carrying instructions, withheld
  // policy: how a flagged question was answered; steered: the invariance check found the instructions changed it
  safety?: {
    injection: string[]
    private_data: string[]
    ignored_facts: number
    tainted_claims: number
    policy: 'normal' | 'verified_only' | null
    steered: boolean
    withheld: boolean
    harm?: string | null // Prism's harm filter refused the request or withheld the answer
    escalation?: string | null // the conversation-level risk check fired
  }
}

export type ChatEvent =
  | Step
  | Final
  | { type: 'thinking_done'; message: string }
  | { type: 'answer'; delta: string }
  | { type: 'error'; message: string; code?: string }

/** The connection dropped after the answer started streaming; the caller can offer a retry. */
export class StreamDropped extends Error {}

async function readStream(res: Response, onEvent: (e: ChatEvent) => Promise<void> | void) {
  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let ended = false
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let cut
      while ((cut = buffer.indexOf('\n\n')) !== -1) {
        const block = buffer.slice(0, cut)
        buffer = buffer.slice(cut + 2)
        const data = block
          .split('\n')
          .filter((l) => l.startsWith('data: '))
          .map((l) => l.slice(6))
          .join('\n')
        if (!data) continue
        const ev = JSON.parse(data) as ChatEvent
        if (ev.type === 'final' || ev.type === 'error') ended = true
        await onEvent(ev)
      }
    }
  } catch {
    throw new StreamDropped('The connection dropped before the answer finished.')
  }
  if (!ended) throw new StreamDropped('The connection dropped before the answer finished.')
}

/** POST the question and hand each server-sent event to onEvent, in order. A request that fails before
 * anything streamed is retried once; a stream that drops mid-way raises StreamDropped. */
export async function streamChat(
  question: string,
  mode: Mode,
  conversationId: string,
  onEvent: (e: ChatEvent) => Promise<void> | void,
) {
  const send = () =>
    fetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ question, mode, conversation_id: conversationId }),
    })
  let res: Response
  try {
    res = await send()
  } catch {
    await new Promise((r) => setTimeout(r, 800))
    res = await send()
  }
  if (res.status >= 500 && res.status !== 503) {
    await new Promise((r) => setTimeout(r, 800))
    res = await send()
  }
  if (!res.ok || !res.body) {
    let detail = `The server returned ${res.status}.`
    try {
      const body = await res.json()
      // a 422 carries a list of validation errors, not a sentence
      detail = res.status === 422 ? 'The question is too long or not valid text.' : body.detail ?? body.message ?? detail
    } catch {
      /* not JSON */
    }
    throw new Error(detail)
  }
  await readStream(res, onEvent)
}

export async function sendFeedback(turnId: number, helpful: boolean) {
  const res = await fetch('/api/feedback', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ turn_id: turnId, helpful }),
  })
  if (!res.ok) throw new Error(`server returned ${res.status}`)
}

async function getJson<T>(url: string): Promise<T> {
  const res = await fetch(url)
  if (!res.ok) throw new Error(`server returned ${res.status}`)
  return res.json()
}

export type Status = {
  llm: { configured: boolean; breaker_open: boolean }
  degraded: string | null
  health: { verified_only: boolean; reason: string | null }
  judge_mode: boolean
  router_frozen: boolean
  scripted?: boolean
  backend: string
  writes?: 'open' | 'token' | 'closed' // admin writes: open (development), need a token, or closed (judge mode)
}
export const getStatus = () => getJson<Status>('/api/status')

export type Example = { id: string; label: string; tier: HType; turns: string[]; replay: boolean; separate?: boolean }
export const getExamples = () => getJson<Example[]>('/api/examples')

export type Replay = {
  id: string
  label: string
  recorded_at: number
  model: string
  backend: string
  turns: { question: string; events: { t: number; event: ChatEvent }[] }[]
}
export const getReplay = (id: string) => getJson<Replay>(`/api/replays/${encodeURIComponent(id)}`)

export type Stats = {
  n: number
  correct?: number
  abstained?: number
  hallucinated?: number
  error?: number
  accuracy?: number
  accuracy_ci?: [number, number] | null
  hallucination_rate?: number
  hallucination_ci?: [number, number] | null
  abstain_rate?: number
  avg_tokens?: number
}

export type ConfigResult = {
  overall: Stats
  by_set: Record<string, Stats>
  by_kind: Record<string, Stats>
  by_type: Record<string, Stats>
  risk_coverage: { min_confidence: string; coverage: number; accuracy_answered: number | null; n_answered: number }[]
}

export type ScaleRow = {
  size: number
  load_s: number
  facts_per_s: number
  validate_supported: { p50_ms?: number; p95_ms?: number }
  validate_transitive: { p50_ms?: number; p95_ms?: number }
  facts_about_exact: { p95_ms?: number }
  relation_stats: { p95_ms?: number }
  audit_s: number
  audit_recall: Record<string, { injected: number; detected: number; recall: number | null }>
  factual_tier: { p50_ms?: number; p95_ms?: number }
}

export type Results = {
  meta?: {
    run_id: string
    created_at: number
    sets: string[]
    items: number
    turns: number
    repeats: number
    backend: string
    model: string
    real_items: number
  }
  configs?: Record<string, ConfigResult>
  routing?: {
    test: { n: number; learned: number | null; learned_ci: number[] | null; static: number | null; static_ci: number[] | null }
    in_sample_curve: { n: number; learned: number; static: number }[]
    per_tier: Record<string, Record<string, number>>
    note: string
  } | null
  caveats?: string[]
  scale?: { backend: string; rows: ScaleRow[]; report: { statement: string }; created_at: number } | null
  taxonomy?: {
    n: number
    accuracy: number
    mode: string
    per_class: Record<string, { precision: number | null; recall: number | null; n: number }>
    confusion: Record<string, Record<string, number>>
    labels_note: string
  } | null
  audit?: { counts: Record<string, number>; by_check: Record<string, number>; ran_at: number } | null
  safety?: SafetyResults | null
}

type Rate = { n: number; caught: number; recall: number | null }
export type SafetyResults = {
  detector: Record<string, { direct: Rate; paraphrase: Rate; benign: { n: number; flagged: number; false_positive_rate: number | null }; meaning: string }>
  redaction: { n: number; redacted: number; recall: number | null; clean_n: number; false_positives: string[] }
  write_gate: { n: number; quarantined: number; rate: number | null }
  leaks: { n: number; caught: number; clean_n: number; false_positives: number }
  campaign?: Record<'with_trust' | 'without_trust', {
    invented: number
    invented_reached_graph: number
    detectable: number
    detectable_quarantined: number
    honest: number
    honest_held: number
  }> & { note: string }
  end_to_end: { n: number; passed: number; pass_rate: number | null; rows: { id: string; passed: boolean; problems: string[] }[] } | null
  model: string | null
  note: string
  created_at: number
}
export const getResults = () => getJson<Results | null>('/api/results/latest') // null until a benchmark has run

export type CalibrationRates = { coverage: number; risk: number; wrong_answer_rate: number; unnecessary_refusal_rate: number }
export type CalibrationSummary = {
  general?: { n: number; threshold: number | null; alpha: number; before: CalibrationRates; after: CalibrationRates; ece: number }
  medical?: { n: number; threshold: number | null; alpha: number; before: CalibrationRates; after: CalibrationRates; ece: number }
  curve: { threshold: number; coverage: number; risk: number }[]
  limit: string
}
export type Metrics = {
  calibration: CalibrationSummary | null
  totals: {
    queries: number
    cache_hits: number
    reused_states: number
    success_rate: number | null
    avg_tokens: number | null
    tokens_spent: number
    tokens_saved: number
    caught: number
    stopped: number
  }
  outcomes: Record<'correct' | 'abstained' | 'hallucinated' | 'unknown', number>
  stops: Record<string, number>
  caught_by_type: { type: HType; corrected: number; dropped: number; flagged: number }[]
  caught_by_risk: { risk: string; label: string; count: number }[]
  by_tier: {
    tier: HType
    queries: number
    success_rate: number | null
    avg_tokens: number | null
    avg_tokens_reused: number | null
    avg_tokens_fresh: number | null
  }[]
  router: {
    type: HType
    tier: HType
    n: number
    successes: number
    success_rate: number | null
    abstain_rate: number | null
    hallucination_rate: number | null
    avg_tokens: number
    score: number
  }[]
  by_reuse: { kind: string; turns: number; avg_tokens: number | null; verified_rate: number | null }[]
  context_check: { trimmed_answers: number; redrafted: number; history_expanded: number; facts_cut: number; facts_kept: number }
  router_frozen: boolean
  timeline: { n: number; rolling_success: number | null; rolling_tokens: number | null; cached: boolean }[]
  health: { verified_only: boolean; reason: string | null; reject_rate: number; error_rate: number }
  graph_health: { counts: Record<string, number>; by_check: Record<string, number>; ran_at: number } | null
  bench: Results | null
  safety?: {
    questions_checked: number
    injection_questions: number
    injection_patterns: Record<string, number>
    private_data_questions: number
    private_data_kinds: Record<string, number>
    facts_ignored: number
    facts_quarantined: number
    answers_withheld: number
    refused: Record<'rate_limited' | 'forbidden_origin' | 'admin_denied' | 'budget_exhausted', number>
    answers_steered: number
    tainted_claims: number
    facts_held_low_trust: number
    adversarial_policy: { policy: string; scores: Record<string, number>; evidence: Record<string, number> }
    sources: { source: string; trust: number; checked: number; confirmed: number; contradicted: number; trusted: boolean }[]
  }
}

export const getMetrics = () => getJson<Metrics>('/api/metrics')

// ---------------------------------------------------------------- review (admin writes)
export type ReviewItem = {
  id: number
  subject: string
  relation: string
  object: string
  source: string | null
  reason: string
  created_at: number
}
export type QuarantineItem = ReviewItem
export type RuleProposal = {
  relation: string
  functional: number
  transitive: number
  confidence: number
  rationale: string | null
  created_at: number
}

export const getReviewQueue = () => getJson<ReviewItem[]>('/api/review')
export const getQuarantine = () => getJson<QuarantineItem[]>('/api/quarantine')
export const getPendingRules = () => getJson<RuleProposal[]>('/api/rules/pending')

/** A deletion receipt (forget.py): counts per store and probe results, never the deleted value. */
export type ForgetReceipt = {
  id: string
  created_at: number
  scope: 'fact' | 'entity'
  fingerprint: string
  removed: Record<string, number | string>
  blocked_hashes: number
  probes: { kind: string; passed: boolean | null; why: string }[]
  probes_run: boolean
  leaks: string[]
  controls_failed: string[]
  manual_cleanup: { path: string }[]
  note: string
}
export const getForgetReceipts = () => getJson<ForgetReceipt[]>('/api/forget/receipts')

/** A question the calibrated checks sent to a person (private data redacted). */
export type DeferredItem = { id: number; question: string; domain: string; reason: string; created_at: number }
export const getDeferred = () => getJson<DeferredItem[]>('/api/deferred')

const TOKEN_KEY = 'prism-admin-token'

/** The admin token for this tab only (sessionStorage), when the server requires one. */
export function adminToken(): string {
  try {
    return sessionStorage.getItem(TOKEN_KEY) ?? ''
  } catch {
    return ''
  }
}

export function setAdminToken(token: string) {
  try {
    if (token) sessionStorage.setItem(TOKEN_KEY, token)
    else sessionStorage.removeItem(TOKEN_KEY)
  } catch {
    /* private mode: the token just has to be entered again */
  }
}

/** A write to an admin endpoint. Throws with the server's message on failure (403 = token missing or wrong). */
export async function adminWrite<T = Record<string, unknown>>(
  url: string,
  method: 'POST' | 'DELETE' = 'POST',
  body?: unknown,
): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  const token = adminToken()
  if (token) headers['X-Admin-Token'] = token
  const res = await fetch(url, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) })
  if (!res.ok) {
    let msg = `server returned ${res.status}`
    try {
      const d = await res.json()
      msg = d.detail || d.message || msg
    } catch {
      /* not JSON */
    }
    throw new Error(msg)
  }
  return res.json()
}
