// Thin client for the Ergonaut API (django-ninja at /api, Django session auth).

export type User = { id: string; username: string; email: string; first_name: string; last_name: string }

export type MessageTagDef = {
  slug: string
  label: string
  description: string
  icon: string
  aliases: string[]
}

export type MessageTagEntry = {
  key: string
  value: string
  tag: string
  source: string
  confidence: number | null
  actor: string
  reason: string
  created_at: string
}

export type MessageTagsResult = {
  session_id: string
  line: number
  tags: string[]
  entries: MessageTagEntry[]
}

export type SessionMessageTagInventory = {
  slug: string
  label: string
  description: string
  icon: string
  aliases: string[]
  count: number
  last_used: string | null
}

export type BotMessageTagsResult = {
  message_tags: MessageTagDef[]
  message_tagging_enabled: boolean
}

export type Bot = {
  name: string
  description: string
  icon?: string // bot.yaml icon (an emoji); '' = its first letter
  color?: string // bot.yaml color: a palette name or hex; '' = picked from the name
  orchestration: boolean
  knowledge: boolean
  parent: string
  root_session_id: string | null
  chats?: { name: string; description: string; session_id: string | null }[]
  message_tags?: MessageTagDef[]
  message_tagging_enabled?: boolean
}

export type Session = {
  id: string
  bot: string
  title: string
  role: string
  parent_id: string | null
  started_by?: string // another bot's chat that started this thread
  started_by_id?: string | null
  status: string
  username: string
  created_at: string
  updated_at: string
  open_in?: number
  open_out?: number
  busy?: boolean // a turn is running now
  unread?: boolean // a reply came after the owner last opened it
  attention?: boolean // the latest turn waits on the user: an approval, a question, or a failure
  engine_type?: string // openai, claude or google: the engine its latest turn ran on
  model?: string // the provider/model picked for this chat ('' = the bot's default)
  effort?: string // reasoning effort picked for this chat ('' = the default, medium)
  resolved_by?: string // the bot that resolved this thread (ergo_thread_resolve)
  resolved_summary?: string // its one-line summary of how the thread ended
  // Threads by status (components/ThreadList): the group, why it waits, the bot's status line.
  bucket?: 'waiting' | 'working' | 'review' | 'idle' | 'resolved' | ''
  waiting_for?: 'approval' | 'question' | 'failure' | 'blocked' | ''
  status_line?: string // the bot's one line from its latest reply (a resolved thread's summary)
  pinned?: boolean
  is_permanent?: boolean
  reply_updates?: boolean // the bot may revise its replies in place (on by default)
  last_activity?: string | null // when its latest turn moved
  workers_running?: number
  workers_total?: number
  prs?: PrLink[] // pull requests it reported, newest first
  pool?: string // this chat's own pool ('' = the user's default / preferred order)
  pool_version?: number // the override's version, sent back when switching
  pool_rolled_from?: string // set when a rollover moved this chat's pool
  pool_route?: { pool?: string; pool_label?: string; route?: string; billing?: string; mode?: string }
  pool_refusal?: PoolRefusal | null // what the chat is stopped on, with the next choices
  tags?: string[] // open key-value tags ("key:value" or bare "key")
  message_tagging_enabled?: boolean
}

export type TagValueHint = { value: string; description: string }
export type TagKeyHint = {
  key: string
  description: string
  exclusive: boolean
  open: boolean | null
  values: TagValueHint[]
}
export type TagHints = { strict: boolean; keys: TagKeyHint[] }
export type ThreadTagEntry = {
  key: string
  value: string
  tag: string
  source: string
  actor: string
  reason: string
  created_at: string
}
export type SessionTagsResult = { id: string; tags: string[]; entries: ThreadTagEntry[] }

export type SessionSearchResult = {
  id: string
  title: string
  bot: string
  resolved: boolean
  last_activity: string | null
  snippet: string
  line: number | null
}

// The Routing page (GET /api/routing): what auto/<tier> chats and Orca tiers pick now.
export type RoutingWindow = {
  label?: string
  used: number | null
  remaining?: number | null
  resets_at: number | null
  status?: string | null
  model?: string | null
  limit: number
}

export type RoutingProvider = {
  name: string
  type: string
  transport: string
  subscription: boolean // a CLI on a subscription, not an API key
  api_key_env: string
  status: 'in_use' | 'standby' | 'skipped' | 'api_key' | 'unavailable'
  reason: string
  windows: Record<string, RoutingWindow>
  reported_at: string | null
  stale?: boolean
}

export type RoutingCandidate = {
  provider: string
  label: string
  ref?: string
  agent?: string
  model?: string
  effort?: string
  state: 'pick' | 'ok' | 'skip' | 'unavailable'
  reason: string
}

export type RoutingSwitch = {
  at: string
  session_id: string | null
  label: string
  tier: string
  from: string
  to: string
  reason: string
}

// One window of a subscription account, as the sync last stored it (see django_ergo.bots.usage_sync).
export type CapacityWindow = {
  key: string
  label: string
  period: string // '5h', '7d', or '' for any other length
  used: number | null // null = unavailable, never 0
  remaining: number | null
  resets_at: number | null
  status: string
  model: string
  observed_at: number | null
  stale: boolean
}

export type CapacityAccount = {
  id: string
  name: string
  providers: string[]
  status: 'ok' | 'stale' | 'error' | 'unavailable'
  error: string
  fetched_at: string | null
  hidden_windows?: string[]
  windows: CapacityWindow[]
}

export type CapacitySync = {
  state: 'empty' | 'healthy' | 'stale' | 'partial' | 'failed'
  running: boolean
  attempted_at: string | null
  succeeded_at: string | null
  error: string
  stale_after: number
}

export type Capacity = { sync: CapacitySync; accounts: CapacityAccount[] }

export type Routing = {
  providers: RoutingProvider[]
  capacity: Capacity
  tiers: { name: string; picked: string; chats: number; candidates: RoutingCandidate[] }[]
  agents: { name: string; candidates: RoutingCandidate[] }[]
  text: string
  text_source: 'page' | 'file' | ''
  file_text: string
  updated_at: string | null
  compiled: boolean
  compiling: boolean
  compile_error: string
  rules: { limits: { provider: string; window: string; max_used: number }[] }
  default_max_used: number
  switches: RoutingSwitch[]
  editable: boolean
}

export type ModelChoice = {
  id: string // provider/model
  name: string
  label: string
  provider: string
  engine_type: string
  available: boolean // selectable now, under the same full rules the backend selects with
  configured?: boolean // listed in the active pool (even when not selectable now)
  status?: string // selectable, no_capacity, pool_disabled, budget_*, not_authorized, ...
  billing?: string // subscription, metered or api
  why?: string // why it isn't available, when it isn't
}

// Model pools (django_ergo.bots.pools; docs/model-pools.md).
export type PoolRefusal = {
  code: string // pool_exhausted, budget_required, provider_disabled, privacy_denied, ...
  message: string
  pool: string
  consumer: string
  next_choices: { name: string; label: string; status: string; metered: boolean }[]
}

export type PoolModel = {
  id: string
  label: string
  billing: string
  available: boolean // selectable now
  configured?: boolean
  status?: string
  why: string
}

// A spend grant (django_ergo.conversation.models.SpendGrant): the only spend authority.
export type PoolGrant = {
  id: string
  grantee: number
  routes: string[]
  budget_usd: string
  per_launch_usd: string | null
  max_output_tokens: number
  valid_from: string
  expires_at: string
  source: string // config (providers.yaml) or issued
  revoked: boolean
  spent_usd: string
  reserved_usd: string
}

export type GrantIssue = {
  grantee: string // username
  budget_usd: string
  expires_at: string // ISO with a timezone
  valid_from?: string
  per_launch_usd?: string
  routes?: string[]
}

export type FundingApproval = {
  budget_usd: string
  expires_at?: string | null
  accounts: string[]
  note: string
  budget_period: 'cumulative' | 'iso_week_utc'
  version: number // the funding revision last inspected; a stale one is refused
  convert_period?: boolean // explicit, audited cumulative <-> weekly conversion
}

export type PoolBudgetWrite = {
  budget_usd: string
  budget_period: 'cumulative' | 'iso_week_utc'
  enabled: boolean
  expires_at?: string | null
  note?: string
  version: number
}

export type WeeklyFamilySummary = {
  family: string
  mapped: number
  total: number
  enabled: boolean
  weekly_usd: string | null
  spent_usd: string
  reserved_usd: string
  expires_at: string | null
  version: number
  history_problem: string
}

export type WeeklyProviderBudget = {
  family: string
  owner_id: string
  actor_id: string | null
  timezone: 'UTC'
  week: string // Monday (UTC date) of the current ISO week
  version: number
  weekly_usd: string | null
  enabled: boolean
  spent_usd: string
  reserved_usd: string
  valid_from: string | null
  expires_at: string | null
  history_problem: string
  accounts: { id: number; identity: string; account_label: string; actor_id: string; assertion: string }[]
}

export type WeeklyConsentWrite = {
  version: number
  weekly_usd: string
  enabled: boolean
  valid_from?: string
  expires_at?: string | null
  timezone: 'UTC'
  note: string
}

export type PoolFunding = {
  version?: number
  timezone?: string
  budget_period?: string
  envelope_id: string | null
  pool: string
  owner: string
  pending: boolean
  configured_ceiling_usd: string | null
  configured_expires_at: string | null
  accounts: { identity: string; label: string; provider_type?: string }[]
  weekly_families?: WeeklyFamilySummary[]
  spent_usd: string
  reserved_usd: string
  approval: {
    id: number
    budget_period?: string
    budget_usd: string
    valid_from: string
    expires_at: string
    accounts: string[]
    actor_id: number
  } | null
}

export type PoolEnvelopeCandidates = {
  pool: string
  accounts: string[]
  problem: string
  envelopes: {
    id: string
    pool: string
    owner_id: number
    accounts: string[]
    in_use: boolean
    continuable: boolean
    spent_usd: string
    reserved_usd: string
  }[]
}

export type PoolRow = {
  name: string
  label: string
  position?: number
  enabled?: boolean
  status: string // eligible, pool_disabled, not_authorized, budget_required, budget_exhausted, budget_expired
  why?: string
  owner?: string // username; '' = a deployment pool
  is_owner?: boolean
  funding_pending?: boolean
  configured_ceiling_usd?: string | null
  manageable?: boolean // this user may change its gates and grants
  selectable_now?: boolean
  grant?: PoolGrant | null // this user's own grant
  grants?: PoolGrant[] // for its owner: the grants issued to others
  tier_available?: Record<string, boolean>
  max_output_tokens?: number
  metered?: boolean
  legacy?: boolean
  locked?: boolean // a privacy-restricted bot's private pool
  rollover_out?: boolean
  allow_auto_entry?: boolean
  budget_usd?: string | null // from this user's grant
  spent_usd?: string | null
  reserved_usd?: string | null
  expires_at?: string | null
  per_launch_usd?: string | null
  version?: number
  routes?: string[]
  models: PoolModel[]
  tiers?: Record<string, string[]>
}

export type PoolProvider = {
  name: string
  type: string
  transport: string
  billing: string
  enabled: boolean
  configured_enabled: boolean
  available: boolean
  version?: number // send it back when switching
}

export type PoolSettings = {
  legacy: boolean
  pools: PoolRow[]
  active: string
  mode: string // auto, manual or private
  scope?: string // chat, user or ''
  selected?: string // the manual pick ('' = preferred order)
  rolled_from?: string // set when an automatic rollover made the pick
  auto_rollover?: boolean
  user_version?: number
  chat_version?: number
  providers?: PoolProvider[]
  reset_times?: Record<string, Record<string, number>>
  editable?: boolean
  paid_paused?: boolean
  paid_pause_version?: string
  enforcement_activated?: boolean
  admin?: boolean // may switch providers
  privacy?: { restricted: boolean; policies: string[]; label: string }
}

export type ChatPools = PoolSettings & {
  chat_pool: string
  chat_version: number
  route: { pool?: string; pool_label?: string; route?: string; billing?: string; mode?: string; rollover?: string[] }
  refusal: PoolRefusal | null
}

export type PoolStatePatch = {
  version: number
  enabled?: boolean
  rollover_out?: boolean
  allow_auto_entry?: boolean
}

export type BotModels = {
  default: string
  default_engine_type: string
  models: ModelChoice[] // what this chat may pick: a privacy-restricted bot gets only its private models
  private_models?: ModelChoice[]
  pool?: { active: string; label: string; mode: string } // with pools configured: the active pool
  privacy?: { restricted: boolean; label: string; policies: string[] }
}

export type DelegatedRequest = {
  id: string
  direction: 'in' | 'out'
  other_session_id: string | null
  other: string
  text: string
  status: 'queued' | 'delivered' | 'waiting' | 'answered' | 'failed'
  reply: string
  approvals?: Approval[] // an out request: what the other chat waits for you to approve before it answers
  approval_call_id?: string | null
  created_at: string
  updated_at: string
}

export type Block =
  | { type: 'text'; text: string }
  | { type: 'thinking'; text: string }
  | { type: 'attachment'; label: string; id?: string; kind?: string; media_type?: string }
  | { type: 'context'; text: string }
  | { type: 'tool_use'; id: string; name: string; input: unknown }
  | { type: 'tool_result'; tool_use_id: string; name?: string; content: unknown; is_error?: boolean }

export type MessageIdentity = {
  kind: 'django_user' | 'bot' | 'telegram_user' | 'system'
  ref: string
  display_name: string
}
export type MessageProvenance = {
  kind: 'forwarded' | 'message' | 'report' | 'reply' | 'event'
  forwarded_by?: MessageIdentity & { session_id?: string; label?: string }
  origin?: {
    session_id: string
    label: string
    message_id?: string
    sequence?: number
    timestamp: string
    source_call?: string
  }
  note?: string
  attachments?: { id: string; filename: string; media_type: string; size?: number | null; session?: string }[]
  reply_to?: string
}
export type Message = {
  line: number
  role: string
  blocks: Block[]
  timestamp: string | null
  author?: MessageIdentity | Record<string, never>
  provenance?: MessageProvenance | Record<string, never>
  tags?: string[]
}

export type Approval = { id: string; name: string; input: unknown; preview?: string; preview_error?: boolean }

export type Compaction = {
  id: string
  upto_sequence: number
  from_sequence?: number
  message_count: number
  reason: string
  created_at: string
  summary?: string
}

export type TurnContext = {
  sections?: { title?: string; tokens?: number; complete?: boolean; text?: string }[]
  compaction?: Compaction | null
  native_messages?: { count: number; first_sequence: number | null } | null
  stubbed_results?: number
  estimated_tokens?: number
  context_window?: number
  compact_at_tokens?: number | null
  // The turn's total over all its requests; request_tokens is the largest single one (null on older turns).
  prompt_tokens?: number
  request_tokens?: number | null
  requests?: number | null
  tool_count?: number
  active_skills?: string[]
  prompt_chars?: number
  section_tokens?: number
  section_tokens_by_title?: Record<string, number>
}

export type Call = {
  id: string
  kind: string
  context?: TurnContext | null
  // in_progress, awaiting_approval, completed, failed, turn_limited or stopped
  status: string
  request: string
  response: { type?: string; text?: string; suggestions?: string[] } | null
  error: string
  first_sequence: number | null
  last_sequence: number | null
  model_name: string
  input_tokens: number
  output_tokens: number
  turns_used: number
  pending_approvals: Approval[]
  tools: string[]
  created_at: string
  error_summary?: string // a failure in plain words
  error_hint?: string // what to do about it
  dismissed?: boolean
}

export type KB = {
  id: string
  name: string
  kind: string
  location: string
  articles: { path: string; title: string; root: boolean }[]
}

export type KBArticle = { path: string; title: string; body: string }

export type CostBucket = {
  name: string
  calls: number
  // Uncached input only; cache writes and reads are separate.
  input_tokens: number
  cache_write_tokens: number
  cache_read_tokens: number
  output_tokens: number
  reasoning_tokens: number // part of output_tokens
  input_cost: number
  cache_write_cost: number
  cache_read_cost: number
  output_cost: number
  cost: number
  unpriced_calls: number
  subscription_calls: number
}

// GET /api/sessions/{id}/usage: one chat's tokens per hour, its own calls and its workers' agents.
// agent_tokens includes agent_tokens_estimated, the part derived from Orca session-file scans.
export type UsageHour = { start: string; thread_tokens: number; agent_tokens: number; agent_tokens_estimated?: number }
export type AgentUsageCoverage = {
  status: 'partial'
  excluded: string[]
  estimated?: string[]
  collection: 'periodic'
  zero_is_conclusive: boolean
}
export type SessionUsage = {
  until: string
  hours: UsageHour[]
  thread_tokens: number
  agent_tokens: number
  agent_tokens_estimated?: number
  agent_usage_complete: boolean
  agent_usage_coverage: AgentUsageCoverage
}

export type UsageTokenParts = {
  input_tokens: number
  output_tokens: number
  cache_write_tokens: number
  cache_read_tokens: number
}
export type SessionUsageHistory = {
  until: string
  timezone: 'UTC'
  agent_usage_complete: boolean
  agent_usage_coverage: AgentUsageCoverage
  days: { date: string; thread_tokens: number; agent_tokens: number; agent_tokens_estimated?: number }[]
  all_time: { thread: UsageTokenParts; agents: UsageTokenParts; agents_estimated?: UsageTokenParts }
  models: { model: string; thread_tokens: number; agent_tokens: number; agent_tokens_estimated?: number }[]
}

// List-price-equivalent view of one population; not an invoice and not subscription quota.
// Passive cost-ledger projection. known_amount is Decimal text; null means every row is unknown, never 0.
export type LedgerBucket = {
  kind: string
  currency: string
  known_amount: string | null
  known_count: number
  unknown_count: number
  operation_count: number
  partial_period_count: number
  undated_count: number
}
export type LedgerCoverageEntry = {
  source: string
  status: string
  granularity: string
  uncertainty: string
  duplicate_rule: string
}
export type Ledger = {
  days: number
  since: string
  until: string
  timezone: string
  bot: string
  basis: string
  buckets: LedgerBucket[]
  coverage: { live_ingestion: boolean; complete: boolean; note: string; sources: LedgerCoverageEntry[] }
}

export type EstimateScope = {
  rows: number
  input_tokens: number // uncached input
  cache_write_tokens: number
  cache_read_tokens: number
  output_tokens: number
  tokens: number
  cache_denominator: number // uncached input + cache writes + cache reads (output excluded)
  cache_hit: number | null // null: denominator 0, nothing recorded
  list_cost: number // priced rows only
  input_cost: number
  cache_write_cost: number
  cache_read_cost: number
  output_cost: number
  priced_rows: number
  unpriced_rows: number
  priced_tokens: number
  unpriced_tokens: number
  unpriced_models: string[]
  no_usage_rows: number
  exact_window: boolean // false: lifetime totals selected by activity in the window
  spillover_rows: number
  spillover_tokens: number
  first_at: string | null
  last_at: string | null
}
export type CostsEstimate = { basis: string; bot: EstimateScope; agents: EstimateScope; combined: EstimateScope }

export type Costs = {
  days: number
  since?: string // explicit UTC window [since, until]
  until?: string
  timezone?: string
  estimate?: CostsEstimate
  total: CostBucket
  by_kind: CostBucket[]
  chat_reply_by_bot: CostBucket[]
  by_model: CostBucket[]
  by_day: { date: string; cost: number; calls: number }[]
  unpriced_models: string[]
  usage: {
    headline: {
      threads: number
      tokens: number
      cache_hit: number
      main_chats: number
      subscription: number
      api_spend: number
      compaction: number
    }
    threads: UsageThread[]
  }
  agents: {
    headline: {
      sessions: number
      tokens: number
      cache_hit: number
      projects: number
      cost: number
      priced_rows?: number
      unpriced_rows?: number
      billed_usd?: number | null
    }
    rows: AgentUsage[]
    by_project: AgentProject[]
  }
}

// Agent work in one repository (every worktree and clone of one remote); key '' collects workers with none recorded.
export type AgentProject = {
  key: string
  name: string
  remote: string
  workers: number
  agents: string[]
  models: string[]
  input_tokens: number
  cache_write_tokens: number
  cache_read_tokens: number
  output_tokens: number
  tokens: number
  cache_hit: number
  requests: number
  cost: number // API-equivalent list price
  unpriced_models: string[]
  last_at: string | null
}

export type UsageThread = {
  id: string
  title: string
  bot: string
  model: string
  role: string
  subscription: boolean
  input_tokens: number
  output_tokens: number
  cache_write_tokens: number
  cache_read_tokens: number
  tokens: number
  cache_hit: number
  share: number
  cost: number
}

export type AgentUsage = {
  worker_id: string
  worker_title: string
  agent: string
  model: string
  chat_id: string
  chat_title: string
  bot: string
  worker_status: string
  input_tokens: number
  cache_write_tokens: number
  cache_read_tokens: number
  output_tokens: number
  reasoning_tokens: number
  tokens: number
  cache_hit: number
  requests: number
  project_key: string
  project: string
  project_remote: string
  branch: string
  cost: number // API-equivalent list price
  priced: boolean
  // Lifetime totals of this worker/model, selected because it was active in the window.
  first_at?: string | null
  last_at?: string | null
  spillover?: boolean // began before the window: tokens are not clipped to it
}

export type BotDetail = Bot & {
  engine: string
  model: string
  timezone: string
  folder: string
  instructions: string
  plugins: string[]
  tools: { name: string; description: string; requires_approval: boolean }[]
  skills: {
    name: string
    description: string
    body: string
    source?: string
    tools?: { name: string; description: string; requires_approval: boolean }[]
    always_in?: string[]
  }[]
  manages_repo?: boolean
  schedules?: {
    name: string
    id: string // stable key; the name may change while it stays
    continuity: boolean // each run's thread lists earlier runs of this schedule
    continuity_runs: number
    cron: string
    timezone: string
    users: string[]
    enabled: boolean
    next_run: string | null
    actions: {
      kind: 'prompt' | 'run' | 'python' | 'if'
      message: string
      to: string
      thread_title: string
      thread_in: string
      run: string
      args: Record<string, unknown>
      save_as: string
      expression: string
      llm: boolean
    }[]
  }[]
  tables?: { name: string; description: string; rows: number | null }[]
  pages?: { path: string; url: string; exists: boolean }[]
  tags?: TagHints
  jobs?: {
    id: number
    name: string
    target: string
    status: string
    error: string
    result: unknown
    created_at: string
    completed_at: string | null
  }[]
}

export type AttachmentFile = {
  id: string
  filename: string
  media_type: string
  kind: string
  size: number | null
  source: 'message' | 'upload' | 'bot'
  message_sequence: number | null
  pinned: boolean
  view: '' | 'page' | 'html' | 'image' | 'pdf' | 'media' | 'markdown' | 'csv' | 'json' | 'text'
  created_at: string
  updated_at: string
  archived_at?: string | null
  link?: PrLink | null // a pull request the bot reported (no stored file)
  thumbnail?: string // a small preview's URL, for images
  // Shared with this chat by a message from another chat; the file stays there.
  shared_from?: { session_id: string; label: string; message_id: string; shared_at: string } | null
}

// A pull request a bot or worker reported (django_ergo.conversation.links); state is read with gh.
export type PrLink = {
  id: string
  url: string
  repo: string
  number: number | null
  title: string
  state: '' | 'open' | 'draft' | 'merged' | 'closed'
  checks: '' | 'passing' | 'failing' | 'pending'
}

// A chat as thread cards and links show it (api/bots.py thread_summary).
export type ThreadSummary = {
  id: string
  title: string
  bot: string
  role: string
  archived: boolean
  attention: boolean
  state: 'working' | 'waiting_for_approval' | 'idle'
  started_by: string
  started_by_id: string
  working_for: number
  waiting_on: number
  workers_running: number
  resolved_by?: string
  resolved_summary?: string
  ready_to_resolve?: boolean // orchestrator.thread_status: its work looks done
}

// A request this chat sent to another chat (ergo_thread_send, ergo_message_up).
export type SentCard = {
  message_id: string
  created_at: string
  status: 'queued' | 'working' | 'waiting' | 'done' | 'failed'
  text: string
  reply: string
  thread: ThreadSummary
  prs: PrLink[]
}

export type SidebarPin = { name: string; url: string; icon?: string; filename?: string }

// Something pinned in a chat: a bot-folder file (chats.<name>.pins) or a pinned chat file.
export type Pin = {
  kind: 'bot_file' | 'file'
  name: string // its title, or the file name
  icon?: string // an emoji; '' = one for the file type (pinIcon)
  url: string
  path?: string
  id?: string
  filename?: string
  exists?: boolean
  view?: AttachmentFile['view'] // how a chat file is shown, when known
}

// POST /api/bots/{bot}/actions/{name}: what a page's ergo.call sends, and the two answers.
export type PageActionBody = {
  args: Record<string, unknown>
  page: string // the pin's path (bot folder) or the attachment id (chat file)
  session_id: string | null
  approval?: string // the token from a needs_approval answer
}
// `result` may carry message (a toast), reload (re-render now) and open (an http(s) URL).
export type PageActionDone = { result: Record<string, unknown> }
export type PageActionApproval = { needs_approval: true; preview: string; approval: string }
export type PageActionResponse = PageActionDone | PageActionApproval

/** The live table stream (EventSource) for the tables a page reads. */
export function tableEventsUrl(bot: string, tables: string[]): string {
  return `/api/bots/${encodeURIComponent(bot)}/tables/events?tables=${tables.map(encodeURIComponent).join(',')}`
}

export type PullRequest = {
  number: number
  title: string
  url: string
  branch: string
  author: string
  created_at: string
  body: string
  additions: number
  deletions: number
  changed_files: number
}

export type Changes = {
  managed_by: string
  repo: string
  mode: string
  draft_diff: string
  pull_requests: PullRequest[]
  error: string
}

// One line of what a worker's agent did: a message, a tool call and its result, or a screen line.
export type WorkerEntry = {
  kind: 'assistant' | 'user' | 'reasoning' | 'tool' | 'result' | 'error' | 'terminal' | string
  text: string
  at: number | null // epoch seconds, when the source has a time
}

// What a worker did lately, kept at its last check (WorkerContext.activity); times in epoch seconds.
export type WorkerActivity = {
  entries: WorkerEntry[]
  source: string // transcript or terminal
  at: number | null // when it last did something
  checked_at: number | null
  waiting: string // what it's waiting on a person for
  liveness: string
  stall_after: number | null // seconds without activity before it counts as stalled
}

// A worker's recent output, read now (live) or as kept at its last check.
export type WorkerLog = {
  id: string
  title: string
  source: string
  entries: WorkerEntry[]
  live: boolean
  error: string
}

// The coding agent a worker runs and its model (django_ergo.bots.workers.agent_info); empty
// strings where an older worker never recorded one.
export type WorkerAgent = {
  agent: string // claude, codex or omp
  model: string // as selected (a tier's pick or an explicit model)
  effort: string
  tier: string
  launch_model: string // the model the agent was seen running, when the manager reports it
}

// Long-running work a chat started (django_ergo.bots.workers).
export type Worker = {
  id: string
  session_id?: string
  title: string
  function: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  progress: string
  result: unknown
  error: string
  step_claims?: number // worker step claims, not model calls
  created_at: string
  completed_at: string | null
  prs?: PrLink[] // pull requests its result links
  activity?: WorkerActivity | null
  agent?: WorkerAgent | null // null for workers that aren't coding agents
}

// One item of a chat's todo list (django_ergo.bots.todos).
export type Todo = {
  content: string
  status: 'pending' | 'in_progress' | 'completed'
}

// A turn the bot scheduled for itself in this chat (django_ergo.bots.wakes); it fires once.
export type Wake = {
  id: string
  due_at: string
  note: string
  chain: number
  status: string
}

export type RecurringWakeAction = 'pause' | 'resume' | 'cancel'

export type RecurringWake = {
  id: string
  note: string
  status: 'active' | 'paused' | 'blocked' | 'cancelled' | 'completed'
  interval_seconds: number
  next_run_at: string | null
  expires_at: string | null
  max_occurrences: number | null
  occurrences: number
  periodic_checkins: boolean
  blocked_reason: string
}

export type SessionDetail = {
  debug_shortcut: boolean
  compactions?: Compaction[]
  session: Session
  messages: Message[]
  calls: Call[]
  requests?: DelegatedRequest[]
  workers?: Worker[]
  todos?: Todo[] // the chat's todo list, kept by the model
  wakes?: Wake[] // the bot's pending self-wake, if it scheduled one
  recurring_wakes?: RecurringWake[]
  inbox?: { id: string; text: string; files: number }[] // sent mid-turn, not yet given to the model
  first_line?: number | null // the oldest line returned
  has_more?: boolean // older messages exist: ask with before=first_line
  message_count?: number // in the whole session
  sent?: SentCard[] // requests this chat sent, newest first
  prs?: PrLink[] // pull requests reported in this chat
  retry_model?: string // an Auto chat's last turn hit a limit: another model in its tier to retry on
}

export type Turn = {
  context?: TurnContext | null
  session_id: string
  call_id: string | null
  type: string | null
  text: string
  suggestions: string[]
  approvals: Approval[]
  error: string
  queued?: boolean
}

export type Version = {
  commit: string
  date: string
  repo: string
  available: boolean
  latest: { tag: string; sha: string; url: string; date: string; name: string } | null
  // Admins only:
  status?: string
  channel?: string
  upgrader?: string
  auto_seconds?: number
  error?: string
  last_check?: { at: number | null; result: string }
  last_attempt?: { at: number | null; status: string; error: string; message: string; tag: string }
}

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

function csrfToken(): string {
  return document.cookie.match(/(?:^|; )csrftoken=([^;]+)/)?.[1] ?? ''
}

async function request<T>(method: string, path: string, body?: unknown, keepalive = false): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    credentials: 'same-origin',
    keepalive,
    headers: {
      'Content-Type': 'application/json',
      ...(method === 'GET' ? {} : { 'X-CSRFToken': csrfToken() }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) {
    let detail = response.statusText
    try {
      detail = (await response.json()).detail ?? detail
    } catch {
      // not JSON
    }
    throw new ApiError(response.status, detail)
  }
  return response.json() as Promise<T>
}

async function upload<T>(path: string, file: File): Promise<T> {
  const form = new FormData()
  form.append('file', file)
  const response = await fetch(`/api${path}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'X-CSRFToken': csrfToken() },
    body: form,
  })
  if (!response.ok) {
    let detail = response.statusText
    try {
      detail = (await response.json()).detail ?? detail
    } catch {
      // not JSON
    }
    throw new ApiError(response.status, detail)
  }
  return response.json() as Promise<T>
}
async function transcribeVoice(
  id: string,
  audio: Blob,
  signal: AbortSignal,
  options?: { contextScope?: 'session' | 'bot_only' },
): Promise<{ text: string }> {
  const form = new FormData()
  form.append('audio', audio, 'recording')
  if (options?.contextScope === 'bot_only') form.append('context_scope', 'bot_only')
  const response = await fetch(`/api/sessions/${encodeURIComponent(id)}/voice`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'X-CSRFToken': csrfToken() },
    body: form,
    signal,
  })
  if (!response.ok) {
    let detail = response.statusText
    try {
      detail = (await response.json()).detail ?? detail
    } catch {
      // not JSON
    }
    throw new ApiError(response.status, detail)
  }
  return response.json() as Promise<{ text: string }>
}

export type IllustrationSuggestion = {
  id: 'timeline' | 'status' | 'plan'
  title: string
  purpose: string
  kind: 'timeline' | 'status' | 'plan'
  evidence_refs: number[]
  availability: 'available' | 'unavailable'
  reason: string
}

export type IllustrationSuggestions = {
  snapshot: string
  as_of_line: number
  suggestions: IllustrationSuggestion[]
}

export type IllustrationResult = {
  attachment: AttachmentFile
  summary: string
  as_of_line: number
}

export type IllustrationJob = {
  id: string
  status: 'queued' | 'running' | 'retrying' | 'succeeded' | 'failed' | 'cancelled'
  as_of_line: number
  attempts: number
  attachment: AttachmentFile | null
  summary: string
  error: string
}

export type ApiKey = { id: string; name: string; hint: string; created_at: string; last_used_at: string | null }

export type RealtimeVoiceEvent = { event_id: string; kind: string; text: string; delivery: string; created_at: string }
export type VoiceTaskUpdate = {
  event_id: string
  text: string
  status: string
  result: string
  error: string
  execution_mode?: 'read_only' | 'normal_thread'
  update_id?: string
  chat_id?: string
  observation?: boolean
}
export type RealtimeVoiceSession = {
  id: string
  chat_id: string
  mode?: string
  status: string
  transcript?: {
    turn_id: string
    event_id?: string
    role: 'user' | 'assistant'
    text: string
    is_final: boolean
    delivery: string
    created_at: string
  }[]
  runtime?: { user_state: string; agent_state: string; observed_at: string | null }
  standby_state?: 'live' | 'requested' | 'closing' | 'standby' | 'resuming'
  created_at?: string
  ended_at?: string | null
  request_budget?: {
    limit: number | null
    remaining: number | null
    collecting: boolean
    inflight: boolean
    inflight_limit?: number
    inflight_count?: number
  }
  briefing?: {
    context: string
    restriction: string
    reason?: string
    delegation_available: boolean | null
    execution_mode?: 'read_only' | 'normal_thread'
    instructions?: string
    voice_event_ids?: string[]
  }
  state?: {
    decisions?: string[]
    constraints?: string[]
    completed_steps?: string[]
    current_step?: string
    pending_task_ids?: string[]
    standby_audio_uncertain?: boolean
    pending_delegation?: {
      id: string
      status: string
      expires_at: string
      fragments: { id: string; text: string }[]
    }
  }
  delegations?: VoiceTaskUpdate[]
  thread_updates?: VoiceTaskUpdate[]
  events: RealtimeVoiceEvent[]
}
/** Browser playback evidence a voice call reports; the server records it as a `client_audio` event. */
export type ClientAudioStatus =
  | 'track_subscribed'
  | 'playback_started'
  | 'playback_blocked'
  | 'playback_failed'
  | 'sound_enabled'
  | 'audio_arriving'
  | 'turn_unplayed'
export type ClientAudioReport = { event_id: string; status: ClientAudioStatus; detail?: string }
export type ClientLifecycleReport = {
  event_id: string
  boundary: 'browser_disconnected' | 'browser_visibility' | 'browser_pagehide'
  reason?: number
  visibility: 'visible' | 'hidden' | 'unknown'
}

export const api = {
  realtimeVoiceConfig: (chatId?: string) =>
    request<{ enabled: boolean; standby_enabled?: boolean; available?: boolean; reason?: string }>(
      'GET',
      `/realtime-voice/config${chatId ? `?chat_id=${encodeURIComponent(chatId)}` : ''}`,
    ),
  realtimeVoiceSessions: (chatId: string) =>
    request<RealtimeVoiceSession[]>('GET', `/realtime-voice/sessions?chat_id=${encodeURIComponent(chatId)}`),
  startRealtimeVoice: (chatId: string) =>
    request<RealtimeVoiceSession>('POST', '/realtime-voice/sessions', { chat_id: chatId }),
  realtimeVoiceSession: (id: string) =>
    request<RealtimeVoiceSession>('GET', `/realtime-voice/sessions/${encodeURIComponent(id)}`),
  realtimeVoiceToken: (id: string) =>
    request<{ url: string; token: string }>('POST', `/realtime-voice/sessions/${encodeURIComponent(id)}/token`),
  standbyRealtimeVoice: (id: string) =>
    request<RealtimeVoiceSession>('POST', `/realtime-voice/sessions/${encodeURIComponent(id)}/standby`),
  resumeRealtimeVoice: (id: string) =>
    request<RealtimeVoiceSession>('POST', `/realtime-voice/sessions/${encodeURIComponent(id)}/resume`),
  endRealtimeVoice: (id: string) =>
    request<RealtimeVoiceSession>('POST', `/realtime-voice/sessions/${encodeURIComponent(id)}/end`),
  reportRealtimeVoiceAudio: (id: string, report: ClientAudioReport) =>
    request<{ recorded: boolean }>('POST', `/realtime-voice/sessions/${encodeURIComponent(id)}/client-audio`, report),
  reportRealtimeVoiceLifecycle: (id: string, report: ClientLifecycleReport) =>
    request<{ recorded: boolean }>(
      'POST',
      `/realtime-voice/sessions/${encodeURIComponent(id)}/client-lifecycle`,
      report,
      true,
    ),
  apiKeys: () => request<ApiKey[]>('GET', '/auth/keys'),
  createApiKey: (name: string) => request<ApiKey & { key: string }>('POST', '/auth/keys', { name }),
  revokeApiKey: (id: string) => request<{ ok: boolean }>('DELETE', `/auth/keys/${id}`),
  csrf: () => request<{ csrftoken: string }>('GET', '/auth/csrf'),
  me: () => request<User>('GET', '/auth/me'),
  login: (username: string, password: string) => request<User>('POST', '/auth/login', { username, password }),
  logout: () => request<{ ok: boolean }>('POST', '/auth/logout'),
  bots: () => request<Bot[]>('GET', '/bots'),
  bot: (name: string) => request<BotDetail>('GET', `/bots/${name}`),
  costsLedger: (days: number, bot = '') =>
    request<Ledger>('GET', `/costs/ledger?days=${days}${bot ? `&bot=${encodeURIComponent(bot)}` : ''}`),
  costs: (days: number, bot = '') =>
    request<Costs>('GET', `/costs?days=${days}${bot ? `&bot=${encodeURIComponent(bot)}` : ''}`),
  version: () => request<Version>('GET', '/version'),
  routing: () => request<Routing>('GET', '/routing'),
  refreshRouting: () => request<Routing>('POST', '/routing/refresh'),
  saveRouting: (text: string) => request<Routing>('PUT', '/routing', { text }),
  resetRouting: () => request<Routing>('DELETE', '/routing'),
  kbs: (bot: string) => request<KB[]>('GET', `/bots/${bot}/kbs`),
  kbArticle: (bot: string, kb: string, path: string) =>
    request<KBArticle>('GET', `/bots/${bot}/kbs/${kb}/article?path=${encodeURIComponent(path)}`),
  sessions: (params: { bot?: string; q?: string; status?: string; tag?: string | string[] } = {}) => {
    const query = new URLSearchParams()
    if (params.bot) query.set('bot', params.bot)
    if (params.q) query.set('q', params.q)
    if (params.status) query.set('status', params.status)
    const tags = Array.isArray(params.tag) ? params.tag : params.tag ? [params.tag] : []
    for (const tag of tags) {
      if (tag) query.append('tag', tag)
    }
    return request<Session[]>('GET', `/sessions?${query}`)
  },
  botTags: (bot: string) => request<TagHints>('GET', `/bots/${encodeURIComponent(bot)}/tags`),
  botMessageTags: (bot: string) =>
    request<BotMessageTagsResult>('GET', `/bots/${encodeURIComponent(bot)}/message-tags`),
  setSessionTags: (id: string, tags: string[]) => request<SessionTagsResult>('POST', `/sessions/${id}/tags`, { tags }),
  patchSessionTags: (id: string, body: { add?: string[]; remove?: string[]; reason?: string }) =>
    request<SessionTagsResult>('PATCH', `/sessions/${id}/tags`, body),
  setMessageTagging: (id: string, enabled: boolean) =>
    request<Session>('POST', `/sessions/${id}/message-tagging`, { enabled }),
  sessionMessageTags: (id: string) => request<SessionMessageTagInventory[]>('GET', `/sessions/${id}/message-tags`),
  patchMessageTags: (id: string, line: number, body: { add?: string[]; remove?: string[]; reason?: string }) =>
    request<MessageTagsResult>('PATCH', `/sessions/${id}/messages/${line}/tags`, body),
  removeMessageTag: (id: string, line: number, tag: string) =>
    request<MessageTagsResult>('DELETE', `/sessions/${id}/messages/${line}/tags/${encodeURIComponent(tag)}`),
  searchSessions: (q: string) =>
    request<SessionSearchResult[]>('GET', `/bots/session-search?q=${encodeURIComponent(q)}`),
  activeWorkers: () => request<Worker[]>('GET', '/workers'),
  openRoot: (bot: string) => request<Session>('POST', `/bots/${bot}/root`),
  openChat: (bot: string, name: string) => request<Session>('POST', `/bots/${bot}/chats/${name}`),
  newThread: (bot: string, title: string, message = '', model = '') =>
    request<Session>('POST', `/bots/${bot}/threads`, { title, message, model }),
  models: (bot: string, session?: string) =>
    request<BotModels>('GET', `/bots/${bot}/models${session ? `?session=${encodeURIComponent(session)}` : ''}`),
  pools: () => request<PoolSettings>('GET', '/pools'),
  poolFunding: (pool: string) => request<PoolFunding>('GET', `/pools/${encodeURIComponent(pool)}/funding`),
  savePoolBudget: (pool: string, body: PoolBudgetWrite) =>
    request<PoolSettings>('POST', `/pools/${encodeURIComponent(pool)}/budget`, body),
  approveFunding: (pool: string, body: FundingApproval) =>
    request<PoolSettings>('POST', `/pools/${encodeURIComponent(pool)}/funding`, body),
  weeklyProviderBudget: (family: string) =>
    request<WeeklyProviderBudget>('GET', `/pools/weekly/${encodeURIComponent(family)}`),
  setWeeklyProviderConsent: (family: string, body: WeeklyConsentWrite) =>
    request<WeeklyProviderBudget>('PUT', `/pools/weekly/${encodeURIComponent(family)}`, body),
  assertWeeklyMapping: (body: {
    identity: string
    owner: string
    account_label: string
    assertion: string
    attempt_ids: string[]
    family: string
  }) => request<WeeklyProviderBudget>('POST', '/pools/weekly-mapping', body),
  poolEnvelopes: (pool: string) =>
    request<PoolEnvelopeCandidates>('GET', `/pools/${encodeURIComponent(pool)}/envelope`),
  linkPoolEnvelope: (pool: string, body: { envelope?: string; fund?: boolean; restore?: boolean; note: string }) =>
    request<PoolSettings>('POST', `/pools/${encodeURIComponent(pool)}/envelope`, body),
  setPaidPause: (paused: boolean, version: string) =>
    request<PoolSettings>('POST', '/pools/paid-pause', { paused, version }),
  updatePoolPreferences: (body: {
    version: number
    active_pool?: string
    auto_rollover?: boolean
    clear_auto_rollover?: boolean
    order?: string[]
  }) => request<PoolSettings>('PATCH', '/pools/preferences', body),
  updatePool: (name: string, body: PoolStatePatch) =>
    request<PoolSettings>('PATCH', `/pools/${encodeURIComponent(name)}`, body),
  updateProvider: (name: string, enabled: boolean, version: number) =>
    request<PoolSettings>('PATCH', `/providers/${encodeURIComponent(name)}`, { enabled, version }),
  issueGrant: (pool: string, body: GrantIssue) =>
    request<PoolSettings>('POST', `/pools/${encodeURIComponent(pool)}/grants`, body),
  revokeGrant: (id: string) => request<PoolSettings>('DELETE', `/pools/grants/${encodeURIComponent(id)}`),
  chatPools: (id: string) => request<ChatPools>('GET', `/sessions/${id}/pool`),
  // chatVersion: this chat's pool_version; version: the user preference version (scope 'user').
  setChatPool: (id: string, pool: string, scope: 'chat' | 'user', chatVersion: number, version?: number) =>
    request<{ session: Session; warning: string }>('POST', `/sessions/${id}/pool`, {
      pool,
      scope,
      version,
      chat_version: chatVersion,
    }),
  setModel: (id: string, model: string) => request<Session>('POST', `/sessions/${id}/model`, { model }),
  setEffort: (id: string, effort: string) => request<Session>('POST', `/sessions/${id}/effort`, { effort }),
  renameSession: (id: string, title: string) => request<{ title: string }>('POST', `/sessions/${id}/title`, { title }),
  // The newest page of messages, or the page before line `before` (`limit` messages, default 50).
  session: (id: string, before?: number, limit?: number, tag?: string | string[]) => {
    const query = new URLSearchParams()
    if (before != null) query.set('before', String(before))
    if (limit != null) query.set('limit', String(limit))
    const tags = Array.isArray(tag) ? tag : tag ? [tag] : []
    for (const item of tags) {
      if (item) query.append('tag', item)
    }
    const qs = query.toString()
    return request<SessionDetail>('GET', `/sessions/${id}${qs ? `?${qs}` : ''}`)
  },
  recurringWakes: (id: string) => request<RecurringWake[]>('GET', `/sessions/${id}/recurring-wakes`),
  controlRecurringWake: (id: string, scheduleId: string, action: RecurringWakeAction) =>
    request<RecurringWake>('POST', `/sessions/${id}/recurring-wakes/${scheduleId}`, { action }),
  voiceConfig: (id: string) =>
    request<{ enabled: boolean; max_duration: number }>('GET', `/sessions/${encodeURIComponent(id)}/voice`),
  transcribeVoice,
  sessionUsage: (id: string, hours = 6) => request<SessionUsage>('GET', `/sessions/${id}/usage?hours=${hours}`),
  sessionUsageHistory: (id: string) => request<SessionUsageHistory>('GET', `/sessions/${id}/usage/history`),
  debugShortcut: (id: string) => request<{ url: string }>('GET', `/sessions/${id}/debug-shortcut`),
  illustrateSuggestions: (id: string, focus = '') =>
    request<IllustrationSuggestions>('POST', `/sessions/${id}/illustrations/suggest`, { focus }),
  illustrate: (id: string, snapshot: string, suggestionIds: string[], custom = '') =>
    request<IllustrationJob>('POST', `/sessions/${id}/illustrations`, {
      snapshot,
      suggestion_ids: suggestionIds,
      custom,
    }),
  illustration: (sessionId: string, jobId: string) =>
    request<IllustrationJob>('GET', `/sessions/${sessionId}/illustrations/${jobId}`),
  cancelIllustration: (sessionId: string, jobId: string) =>
    request<IllustrationJob>('DELETE', `/sessions/${sessionId}/illustrations/${jobId}`),
  workerLog: (sessionId: string, workerId: string) =>
    request<WorkerLog>('GET', `/sessions/${sessionId}/workers/${workerId}/log`),
  callContext: (id: string) => request<TurnContext | null>('GET', `/calls/${id}/context`),
  compaction: (sessionId: string, id: string) =>
    request<{ summary: string }>('GET', `/sessions/${sessionId}/compactions/${id}`),
  call: (id: string) =>
    request<Call & { system_prompt: string; transcript: unknown[]; metadata: unknown }>('GET', `/calls/${id}`),
  // While a turn runs, "send" steers it and "interrupt" stops it and starts a new one.
  send: (
    id: string,
    text: string,
    attachmentIds: string[] = [],
    mode: 'send' | 'interrupt' = 'send',
    activeTagScope: string[] = [],
  ) =>
    request<Turn>('POST', `/sessions/${id}/messages`, {
      text,
      attachment_ids: attachmentIds,
      mode,
      ...(activeTagScope.length ? { active_tag_scope: activeTagScope } : {}),
    }),
  stop: (id: string) => request<Turn>('POST', `/sessions/${id}/stop`),
  resume: (id: string, model = '') =>
    request<Turn>('POST', `/sessions/${id}/resume${model ? `?model=${encodeURIComponent(model)}` : ''}`),
  dismissCall: (callId: string) => request<Call>('POST', `/calls/${callId}/dismiss`),
  unsend: (id: string, itemId: string) =>
    request<{ text: string; attachment_ids: string[] }>('DELETE', `/sessions/${id}/inbox/${itemId}`),
  // One answer per waiting tool call, by its id.
  decide: (
    id: string,
    decisions: Record<string, boolean>,
    shown_approvals: Approval[],
    shown_call_id?: string | null,
  ) => request<Turn>('POST', `/sessions/${id}/approvals`, { decisions, shown_approvals, shown_call_id }),
  revalidateApproval: (id: string, call_id: string, shown_approvals: Approval[]) =>
    request<Turn>('POST', `/sessions/${id}/approvals/revalidate`, { call_id, shown_approvals }),
  close: (id: string) => request<Session>('POST', `/sessions/${id}/close`),
  setPermanent: (id: string, is_permanent: boolean) =>
    request<Session>('POST', `/sessions/${id}/permanent`, { is_permanent }),
  setReplyUpdates: (id: string, enabled: boolean) =>
    request<Session>('POST', `/sessions/${id}/reply-updates`, { enabled }),
  pinSession: (id: string, pinned: boolean) => request<Session>('POST', `/sessions/${id}/pin`, { pinned }),
  changes: (bot: string) => request<Changes>('GET', `/bots/${bot}/changes`),
  changeDiff: (bot: string, n: number) => request<{ diff: string }>('GET', `/bots/${bot}/changes/${n}/diff`),
  mergeChange: (bot: string, n: number) => request<{ result: string }>('POST', `/bots/${bot}/changes/${n}/merge`),
  closeChange: (bot: string, n: number) => request<{ result: string }>('POST', `/bots/${bot}/changes/${n}/close`),
  discardDraft: (bot: string) => request<{ result: string }>('POST', `/bots/${bot}/changes/draft/discard`),
  attachments: (id: string, tags: string[] = []) =>
    request<AttachmentFile[]>(
      'GET',
      `/sessions/${id}/attachments${tags.length ? `?${new URLSearchParams(tags.map(tag => ['tag', tag])).toString()}` : ''}`,
    ),
  uploadAttachment: (id: string, file: File) => upload<AttachmentFile>(`/sessions/${id}/attachments`, file),
  deleteAttachment: (id: string) => request<{ ok: boolean }>('DELETE', `/attachments/${id}`),
  downloadUrl: (id: string) => `/api/attachments/${id}/download`,
  viewUrl: (id: string) => `/api/attachments/${id}/download?inline=true`,
  avatarUrl: (author: MessageIdentity) =>
    `/api/authors/${encodeURIComponent(author.kind)}/${encodeURIComponent(author.ref)}/avatar`,
  botTree: (bot: string, version = 'live') =>
    request<{ files: { path: string; size: number; status: string }[]; truncated: boolean }>(
      'GET',
      `/bots/${bot}/tree?version=${encodeURIComponent(version)}`,
    ),
  botSource: (bot: string, path: string, version = 'live') =>
    request<{
      path: string
      size: number
      media_type: string
      text: string | null
      url: string
      deleted: boolean
      diff: string
    }>(
      'GET',
      `/bots/${bot}/source/${path.split('/').map(encodeURIComponent).join('/')}?version=${encodeURIComponent(version)}`,
    ),
  botProposals: (bot: string) =>
    request<{
      managed_by: string
      error?: string
      proposals: {
        version: string
        title: string
        number: number | null
        url: string
        changed: Record<string, string>
      }[]
    }>('GET', `/bots/${bot}/proposals`),
  botErrors: () => request<{ folder: string; name: string; error: string }[]>('GET', '/bot-errors'),
  tableRows: (bot: string, table: string, opts: { page?: number; order?: string; q?: string } = {}) =>
    request<{
      table: string
      description: string
      fields: { name: string; type: string }[]
      count: number
      page: number
      page_size: number
      rows: Record<string, unknown>[]
    }>(
      'GET',
      `/bots/${bot}/tables/${encodeURIComponent(table)}/rows?page=${opts.page ?? 1}&order=${encodeURIComponent(opts.order ?? '')}&q=${encodeURIComponent(opts.q ?? '')}`,
    ),
  allPins: () => request<Record<string, SidebarPin[]>>('GET', '/pins'),
  pins: (id: string) => request<Pin[]>('GET', `/sessions/${id}/pins`),
  pin: (id: string, pinned: boolean) => request<AttachmentFile>('POST', `/attachments/${id}/pin`, { pinned }),
  pageAction: (bot: string, name: string, body: PageActionBody) =>
    request<PageActionResponse>('POST', `/bots/${encodeURIComponent(bot)}/actions/${encodeURIComponent(name)}`, body),
}
