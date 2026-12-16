// 与 hypo_agent/schema 及 docs/contracts 中的模型一一对应。
export type ApiError = { code: string; message: string; retryable?: boolean };
export type Label = { info_class: string; node_id?: string | null };
export type Content = { type: "text" | "voice" | "image" | "file"; text?: string | null; file_id?: string | null };
export type Place = { id: string; kind: "direct" | "group"; title: string };
export type Sender = { account: string; display_name: string };

export type ActionScore = { probability: number; threshold: number; met: boolean; suggested: boolean };

export type Tags = {
  person: { person_id?: string | null; known: boolean; level: number };
  from_owner: boolean;
  to_assistant: boolean;
  matter: { category: string; about_owner: number; needs_action: number; urgent: number };
  actions?: Record<string, ActionScore>;
  owner_node: { node_id: string; confidence: number; by: "binding" | "judge" }[];
  route: { action: "direct" | "director" | "record_only" | "hold"; node_id?: string | null; reason: string; reason_code?: string | null };
};

export type BatchStatus = "open" | "closed" | "waiting_judge" | "routed" | "done" | "failed";
export type Batch = {
  id: string;
  place_key: string;
  event_ids: string[];
  opened_at: string;
  closed_at?: string | null;
  close_reason?: string | null;
  tags?: Tags | null;
  status: BatchStatus;
  stage?: string | null;
  config_version?: number | null;
  attempts: number;
  last_error?: ApiError | null;
};

export type Event = {
  id: string;
  kind: "message" | "timer" | "task_report" | "system";
  occurred_at: string;
  received_at: string;
  channel_id?: string | null;
  seen_from?: "owner" | "assistant" | null;
  from_self?: boolean | null;
  place?: Place | null;
  sender?: Sender | null;
  content: Content[];
  mentions_assistant: boolean;
  payload?: Record<string, unknown> | null;
  bat_id: string;
  enrich: { transcript?: { status: string; text?: string | null } | null };
  disposition: "accepted" | "ignored";
};

export type Refs = {
  node_id?: string | null;
  person_id?: string | null;
  dlv_id?: string | null;
  snd_id?: string | null;
  ask_id?: string | null;
  tsk_id?: string | null;
  cap_id?: string | null;
};

export type JournalOutcome = "ok" | "skipped" | "blocked" | "failed";
export type JournalEntry = {
  id: string;
  at: string;
  trace_id: string;
  evt_id?: string | null;
  module: string;
  action: string;
  summary: string;
  detail: Record<string, unknown>;
  confidence?: number | null;
  outcome: JournalOutcome;
  duration_ms: number;
  config_version: number;
  refs: Refs;
};

export type Delivery = {
  id: string;
  trace_id: string;
  node_id: string;
  expect: "reply" | "relay" | "task" | "note";
  status: "queued" | "submitted" | "finished" | "failed" | "cancelled";
  attempts: number;
  last_error?: ApiError | null;
};

export type SendTarget = { place: string } | { person_id: string } | { owner_tier: "important" | "nightly" | "info"; topic?: string | null };
export type SendStatus =
  | "received" | "relayed" | "blocked" | "waiting_ask" | "deferred" | "approved"
  | "sending" | "sent" | "failed" | "unknown" | "dry_run";
export type GateVerdict = {
  decision: "allow" | "block" | "ask_owner" | "defer";
  reason: string;
  failed_labels: Label[];
  ask_id?: string | null;
  decided_by: "rules" | "owner";
};
export type SendRequest = {
  id: string;
  trace_id: string;
  from_node: string;
  kind: "say" | "file" | "notify_owner";
  target: SendTarget;
  content: { type: "text" | "file"; text?: string | null; file_id?: string | null }[];
  deferrable: boolean;
  labels: Label[];
  status: SendStatus;
  verdict?: GateVerdict | null;
  attempts: number;
  last_error?: ApiError | null;
};

export type AskChange = { subject: string; before: string; after: string };
export type Ask = {
  id: string;
  code: number;
  trace_id: string;
  from_node: string;
  question: string;
  context: { who: string; where: string; quote: string; guess: string };
  options: string[];
  urgency: "now" | "nightly";
  default_option?: string | null;
  change?: AskChange | null;
  blocks?: { snd_id: string } | { cap_id: string } | { tsk_id: string; action_kind?: string } | null;
  status: "open" | "answered" | "expired";
  answer?: { choice: string; note?: string | null; via: "chat" | "console" } | null;
  expires_at: string;
};

export type CapCall = {
  id: string;
  trace_id: string;
  from_node: string;
  capability_id: string;
  args: Record<string, unknown>;
  status: "received" | "waiting_ask" | "running" | "ok" | "failed" | "denied" | "unknown";
  result?: Record<string, unknown> | null;
  last_error?: ApiError | null;
};

export type Task = {
  id: string;
  trace_id: string;
  owner_node: string;
  title: string;
  brief: string;
  status: "running" | "waiting_owner" | "waiting_other" | "done" | "failed" | "timed_out";
  due?: string | null;
  last_note: string;
  updated_at: string;
};

export type TraceSummary = {
  batch: Batch;
  summary: string;
  last_at: string;
  outcomes: string[];
  node_ids: string[];
  person_ids: string[];
  // 以下为后端补充中的字段，缺省时页面从批次详情推算或不显示
  first_text?: string | null;
  person_names?: string[];
  place_name?: string | null;
  channel_name?: string | null;
  category_name?: string | null;
  node_names?: string[];
  steps?: TraceStep[];
  has_blocked_sends?: boolean;
  has_unsent_sends?: boolean;
  has_open_asks?: boolean;
  result?: BatchResult | null;
};
export type TraceStep = {
  module: string;
  module_name?: string | null;
  action: string;
  summary: string;
  outcome: JournalOutcome;
  confidence?: number | null;
  at: string;
};
export type BatchResult =
  | "failed" | "blocked" | "waiting_ask" | "waiting_judge" | "in_progress"
  | "deferred" | "dry_run" | "sent" | "record_only";
export type TracesResponse = { items: TraceSummary[]; next_before?: string | null };
export type TraceResponse = {
  batch: Batch;
  events: Event[];
  journal: JournalEntry[];
  deliveries: Delivery[];
  sends: SendRequest[];
  asks: Ask[];
  cap_calls: CapCall[];
  tasks: Task[];
};

export type Facet = { id: string; name: string };
export type FacetsResponse = {
  categories: Facet[];
  nodes: Facet[];
  persons: Facet[];
  outcomes: Facet[];
  info_classes?: Facet[];
  capabilities?: Facet[];
  places?: Facet[];
  channels?: Facet[];
  results?: Facet[];
  modules?: Facet[];
};
export type ModuleHealth = { id: string; name: string; processed: number; failures: number; ok: boolean; detail?: string; skipped?: number };
export type ComponentHealth = { id: string; name: string; ok: boolean; detail: string };
export type OverviewResponse = {
  modules: ModuleHealth[];
  adapters: ComponentHealth[];
  runtime: ComponentHealth;
  judge?: ComponentHealth | null;
  config_version: number;
  system_journal: JournalEntry[];
};
export type DigestItem = { snd_id: string; trace_id?: string | null; topic: string; text: string; from_node: string; created_at: string; sent_at?: string | null };
export type DigestGroup = { place_key: string; title: string; message_count: number; highlights: string[]; bat_ids: string[]; evt_ids?: string[]; points: string[]; hint?: string };
export type DigestResponse = { items: DigestItem[]; text: string; asks?: Ask[]; groups?: DigestGroup[]; deadline_questions?: { event_id: string; bat_id: string; title: string }[]; deadline_question_prompt?: string };
export type AsksResponse = { items: Ask[] };
export type FollowUp = {
  id: string; bat_id: string; place_key: string; place_title: string;
  person_id?: string | null; person_name: string; question_evt_id: string; question_text: string;
  probability: number; tier: string; timeout_s: number;
  started_at: string; due_at: string; created_at: string; backfill: boolean;
  status: "waiting" | "replied" | "overdue" | "lapsed" | "cancelled"; triggers: ("judge" | "mention" | "stand_in")[]; stop_reason?: string | null; stopped_at?: string | null;
  snd_id?: string | null; send_status?: string | null; replied_at?: string | null; reply_evt_id?: string | null;
  related_bat_ids: string[]; reply_after_due_s?: number | null; reply_delay_s?: number | null;
};
export type FollowUpStats = {
  total: number; waiting: number; replied_in_time: number; replied_late: number; reminded: number;
  reminded_then_replied: number; reminded_no_reply: number; lapsed: number; by_tier: Record<string, number>; reminded_by_tier: Record<string, number>; cancelled: number;
  by_trigger: Record<string, number>; reminded_by_trigger: Record<string, number>; by_place: Record<string, number>; reminded_by_place: Record<string, number>;
};
export type KnowledgeEvidence = { evt_id: string; bat_id?: string | null; at: string; place_key: string; speaker: string; person_id?: string | null; quote: string };
export type KnowledgeEntry = {
  id: string; place_key: string; place_title: string; category: string; key: string; title: string;
  status: "unconfirmed" | "confirmed" | "rejected"; evidence: KnowledgeEvidence[]; person_ids: string[];
  created_at: string; updated_at: string; decided_at?: string | null; updated_since_decision: boolean;
};
export type KnowledgeResponse = { enabled: boolean; items: KnowledgeEntry[]; counts: Record<string, number> };
export type ReportMeta = {
  rel_path: string;
  date: string;
  title: string;
  summary: string;
  created_at: string;
  tsk_id?: string | null;
  trace_id?: string | null;
  ask_id?: string | null;
  machine?: string | null;
  driver?: string | null;
  model?: string | null;
  report_model?: string | null;
  status: string;
  has_secrets: boolean;
};
export type ReportDetail = ReportMeta & { markdown: string };
export type ReportsResponse = { items: ReportMeta[] };
export type FollowUpsResponse = { enabled: boolean; dry_run: boolean; items: FollowUp[]; stats: FollowUpStats; settings?: { key: string; value: boolean | number | string; guide_id?: string | null; active: boolean }[] };
export type Presets = { places: Place[]; senders: Sender[] };

// 架构总览（GET /v1/console/architecture），由 archModel.ts 从接口响应整理而来。
export type ArchKind = "once" | "sess" | "code" | "store" | "ext";
export type ArchColumn = "中" | "左上" | "左下" | "右";
export type ArchGroup = { id: string; name: string; note: string; column: ArchColumn; cols: number };
export type ArchRole = { id: string; name: string; note: string };
export type ArchModule = {
  id: string;
  name: string;
  note: string;
  group: string;
  kind: ArchKind;
  core: boolean;
  configDriven?: boolean;
  program?: string;
  progress: "未开始" | "进行中" | "完成" | string;
  openBugs: number;
  processed: number | null;
  failures: number | null;
  skipped?: number;
  ok: boolean;
  detail: string;
  fake: boolean;
  impl: "real" | "fake" | "none";
  fakeDetail?: string;
  span?: number;
};
export type ArchLink = { from: string; to: string; label: string; path: string; both: boolean };
export type Architecture = {
  title: string;
  roles: ArchRole[];
  groups: ArchGroup[];
  modules: ArchModule[];
  links: ArchLink[];
};
