/**
 * API client for the Agentic KG backend.
 */

// Staging serves the UI and proxies API calls server-side, so the browser
// uses same-origin paths (`/api/...`). Local development may still point
// `NEXT_PUBLIC_API_URL` straight at the API.
const API_URL = process.env.NEXT_PUBLIC_API_URL || '';

export type Role = 'viewer' | 'reviewer' | 'admin';
export type UserStatus = 'active' | 'disabled';
export type AccessRequestStatus = 'pending' | 'approved' | 'denied';

export interface AuthMe {
  email: string;
  role: Role | null;
  status: UserStatus | null;
  authorised: boolean;
  machine: boolean;
}

export interface AppUser {
  email: string;
  role: Role;
  status: UserStatus;
  created_at: string;
  created_by: string;
  updated_at: string;
  updated_by: string;
}

export interface AppUserListResponse {
  users: AppUser[];
  total: number;
}

export interface AccessRequest {
  id: string;
  email: string;
  requested_at: string;
  note: string;
  status: AccessRequestStatus;
  decided_by: string | null;
  decided_at: string | null;
  role_granted: Role | null;
}

export interface AccessRequestListResponse {
  requests: AccessRequest[];
  total: number;
}

export interface ProblemSummary {
  id: string;
  statement: string;
  domain: string | null;
  status: string;
  confidence: number | null;
  created_at: string | null;
  origin: string | null;
}

export interface ProblemDetail extends ProblemSummary {
  assumptions: { text: string; implicit: boolean; confidence: number }[];
  constraints: { text: string; type: string; confidence: number }[];
  datasets: { name: string; url: string | null; available: boolean }[];
  metrics: { name: string; description: string | null; baseline_value: number | null }[];
  baselines: { name: string; paper_doi: string | null }[];
  evidence: {
    source_doi: string | null;
    source_title: string | null;
    section: string | null;
    quoted_text: string | null;
  } | null;
  extraction_metadata: {
    extraction_model: string | null;
    confidence_score: number | null;
    extractor_version: string | null;
    human_reviewed: boolean;
  } | null;
  updated_at: string | null;
}

export interface ProblemListResponse {
  problems: ProblemSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface PaperSummary {
  doi: string;
  title: string;
  authors: string[];
  year: number | null;
  venue: string | null;
}

export interface PaperDetail extends PaperSummary {
  abstract: string | null;
  arxiv_id: string | null;
  pdf_url: string | null;
  citation_count: number | null;
}

export interface PaperListResponse {
  papers: PaperSummary[];
  total: number;
  limit: number;
  offset: number;
}

// DOI values contain a slash, so the in-app paper route is a catch-all
// (`/papers/[...doi]`). Encode each segment and let the page re-join them.
export function paperPath(doi: string): string {
  return '/papers/' + doi.split('/').map(encodeURIComponent).join('/');
}

export interface SearchResult {
  problem: ProblemSummary;
  score: number;
  match_type: string;
}

export interface SearchResponse {
  results: SearchResult[];
  query: string;
  total: number;
}

export interface ExtractedProblem {
  statement: string;
  domain: string | null;
  confidence: number;
  quoted_text: string;
}

export interface ExtractResponse {
  success: boolean;
  paper_title: string | null;
  problems_extracted: number;
  relations_found: number;
  duration_ms: number;
  problems: ExtractedProblem[];
  stages: { stage: string; success: boolean; duration_ms: number; error: string | null }[];
}

export interface Stats {
  total_problems: number;
  total_papers: number;
  problems_by_status: Record<string, number>;
  problems_by_domain: Record<string, number>;
}

export interface Health {
  status: string;
  version: string;
  neo4j_connected: boolean;
}

export interface GraphNode {
  id: string;
  label: string;
  type: 'problem' | 'paper' | 'topic' | 'domain';
  properties: Record<string, unknown>;
}

export interface GraphLink {
  source: string;
  target: string;
  type: string;
  properties?: Record<string, unknown>;
}

export interface GraphResponse {
  nodes: GraphNode[];
  links: GraphLink[];
}

// Topics (graph side panel -> topic detail)
export interface TopicSummary {
  id: string;
  name: string;
  level: string;
  parent_id: string | null;
  source: string;
  description: string | null;
  problem_count: number;
  paper_count: number;
}

export interface TopicDetail extends TopicSummary {
  parent: TopicSummary | null;
  children: TopicSummary[];
}

export interface TopicProblemsResponse {
  topic_id: string;
  problems: ProblemSummary[];
  total: number;
  include_subtopics: boolean;
}

// PipelineRun types (nightly reports; see docs/design/nightly-pipeline-contract.md)
export interface PipelineTotals {
  papers_seen: number;
  papers_new: number;
  committed_operations: number;
  deferred_candidates: number;
  honest_nulls: number;
}

export interface PipelineRunSummary {
  run_id: string;
  started_at: string;
  finished_at: string | null;
  status: string;
  trigger: string;
  namespace: string;
  totals: PipelineTotals;
  budget_stopped: boolean;
  failures_count: number;
  review_queue_size: number | null;
}

export interface PipelineQueryResult {
  query_id: string;
  query: string;
  topic: string;
  limit: number;
  papers_seen: number;
  papers_new: number;
  status: string;
  error: string | null;
}

export interface PipelineBudget {
  max_papers: number;
  max_llm_usd: number;
  est_llm_usd: number;
  stopped_by_budget: boolean;
}

export interface PipelineFailure {
  step: string;
  message: string;
  log_url: string | null;
}

export interface ReviewAgreement {
  entity_type: string;
  decided: number;
  agreed: number;
  agreement_rate: number | null;
}

export interface PipelineRun {
  run_id: string;
  started_at: string;
  finished_at: string | null;
  status: string;
  trigger: string;
  namespace: string;
  queries: PipelineQueryResult[];
  totals: PipelineTotals;
  deferral_reasons: Record<string, number>;
  budget: PipelineBudget;
  review_queue_size: number | null;
  adviser_verdicts: Record<string, number>;
  adviser_human_agreement: Record<string, ReviewAgreement>;
  proposed_queries: Record<string, unknown>[];
  failures: PipelineFailure[];
  git_sha: string;
  image: string;
}

// Review queue (nightly P2)
export interface ReviewEvidenceRef {
  evidence_id: string;
  relationship: string | null;
  content: string | null;
}

export interface ReviewItemSummary {
  id: string;
  run_id: string;
  candidate_id: string;
  candidate_kind: string;
  entity_type: string | null;
  candidate_summary: string;
  adviser_verdict: string;
  confidence: number | null;
  adviser_abstained: boolean;
  status: string;
  committable: boolean;
  commit_blocker: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface ReviewItemDetail extends ReviewItemSummary {
  namespace: string;
  candidate_payload: Record<string, unknown>;
  evidence_refs: ReviewEvidenceRef[];
  rationale: string;
  adviser_type: string;
  adviser_version: string;
  adviser_model_id: string;
  adviser_model_version: string;
  prompt_version: string;
  decided_by: string | null;
  decision_note: string | null;
  committed_epoch: number | null;
  committed_identity_ids: string[];
}

export interface ReviewItemListResponse {
  items: ReviewItemSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface PipelineRunListResponse {
  runs: PipelineRunSummary[];
  next_cursor: string | null;
}

// Workflow types
export interface WorkflowStatus {
  run_id: string;
  status: string;
  current_step: string;
  created_at: string;
  updated_at: string;
  step_started_at?: string;
  lease_until?: string;
  tag?: string;
  total_steps: number;
  completed_steps: number;
  error?: string;
  execution_mode?: string;
  dispatch_result?: string;
  job_execution?: string;
  dispatch_error?: string;
  dispatched_at?: string;
  worker_started_at?: string;
  heartbeat_at?: string;
  failure_kind?: string;
  retryable?: boolean;
  dispatch_latency_seconds?: number | null;
}

export interface WorkflowRecommendation {
  action: string;
  rationale: string;
  confidence: number | null;
  details: Record<string, unknown>;
  provenance_abstained: boolean | null;
  produced_at: string;
}

export interface ExperimentTierOption {
  tier: number;
  label: string;
  available: boolean;
  reason: string;
  default_budget_usd: number;
  max_requests: number;
  max_input_tokens: number;
  max_output_tokens: number;
  wall_clock_seconds: number;
  memory: string;
  models: string[];
  datasets: string[];
}

export interface ExperimentDatasetOption {
  name: string;
  task: string;
  version: string;
  licence: string;
  bundled: boolean;
}

export interface ExperimentOptions {
  default_tier: number;
  tiers: ExperimentTierOption[];
  models: string[];
  datasets: ExperimentDatasetOption[];
  server_max_usd: number;
}

export interface WorkflowState {
  run_id: string;
  status: string;
  current_step: string;
  created_at?: string;
  updated_at?: string;
  step_started_at?: string;
  topic_filter?: string | null;
  tag?: string | null;
  ranked_problems: Record<string, unknown>[];
  selected_problem_id: string | null;
  proposal: Record<string, unknown> | null;
  evaluation_result: Record<string, unknown> | null;
  synthesis_report: Record<string, unknown> | null;
  messages: { agent: string; content: string; timestamp: string }[];
  errors: string[];
  pending_gate?: string | null;
  gate_recommendation?: WorkflowRecommendation | null;
  experiment_config?: Record<string, unknown> | null;
  experiment_options?: ExperimentOptions | null;
  lease_until?: string;
  execution_mode?: string;
  dispatch_result?: string;
  job_execution?: string;
  dispatch_error?: string;
  dispatched_at?: string;
  worker_started_at?: string;
  heartbeat_at?: string;
  failure_kind?: string;
  retryable?: boolean;
  dispatch_latency_seconds?: number | null;
}

export interface StartWorkflowResponse {
  run_id: string;
  status: string;
  websocket_url: string;
}

export interface ResearchAgentRecommendation {
  action: string;
  rationale: string;
  confidence: number | null;
  details: Record<string, unknown>;
  provenance_abstained: boolean | null;
  produced_at: string;
}

export interface ResearchGateDecision {
  gate: string;
  decision: string;
  decided_by: string;
  decided_at: string;
  note: string;
  edited_data: Record<string, unknown> | null;
  cycle_id: string;
  workflow_run_id: string;
  policy_version: string;
  agent_recommendation: ResearchAgentRecommendation | null;
  human_decision: string | null;
  agreed: boolean | null;
  disagreement_reason: string;
}

export interface ResearchWorkflow {
  workflow_run_id: string;
  problem_id: string;
  problem_statement: string;
  state: string;
  current_step: string;
  pending_gate: string | null;
  started_at: string;
  updated_at: string;
  finished_at: string | null;
  gate_decisions: ResearchGateDecision[];
  error: string | null;
}

export interface ResearchCycle {
  cycle_id: string;
  namespace: string;
  started_at: string;
  finished_at: string | null;
  status: string;
  trigger: string;
  policy_version: string;
  selected_problems: string[];
  workflow_runs: ResearchWorkflow[];
  budget: {
    max_llm_usd: number;
    est_llm_usd: number;
    max_experiments: number;
    experiments: number;
    max_wall_seconds: number;
    wall_seconds: number;
    stopped_by_budget: boolean;
  };
  git_sha: string;
  image: string;
  note: string | null;
}

export interface ResearchCycleListResponse {
  cycles: ResearchCycle[];
  total: number;
}

export interface PendingResearchGate {
  cycle_id: string;
  workflow_run_id: string;
  problem_id: string;
  problem_statement: string;
  gate: string;
  updated_at: string;
  recommendation: ResearchAgentRecommendation | null;
}

export interface PendingResearchGateListResponse {
  gates: PendingResearchGate[];
  total: number;
}

export interface ResearchGateDisagreement {
  cycle_id: string;
  workflow_run_id: string;
  gate: string;
  agent_action: string;
  human_decision: string;
  decided_by: string;
  decided_at: string;
  reason: string;
}

export interface ResearchGateAgreement {
  gate: string;
  mode: string;
  decisions: number;
  agreed: number;
  agreement_rate: number | null;
  lower_bound: number | null;
  min_decisions: number | null;
  min_agreement_lower_bound: number | null;
  promotion_met: boolean;
  last_disagreements: ResearchGateDisagreement[];
}

export interface ResearchAgreementResponse {
  since: string | null;
  total_decisions: number;
  total_agreed: number;
  gates: ResearchGateAgreement[];
}

async function fetchAPI<T>(endpoint: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_URL}${endpoint}`, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...options?.headers,
    },
  });

  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: res.statusText }));
    const detail = error?.detail;
    const message =
      typeof detail === 'string'
        ? detail
        : detail?.message || (detail ? JSON.stringify(detail) : '');
    throw new Error(message || res.statusText || 'API request failed');
  }

  return res.json();
}

export const api = {
  // Health & Stats
  health: () => fetchAPI<Health>('/health'),
  stats: () => fetchAPI<Stats>('/api/stats'),

  // Verified human identity and role (IAP email in staging; dev admin locally).
  me: () => fetchAPI<AuthMe>('/api/me'),

  // Access requests (self-service).
  requestAccess: (note: string) =>
    fetchAPI<AccessRequest>('/api/access-requests', {
      method: 'POST',
      body: JSON.stringify({ note }),
    }),

  myAccessRequest: () =>
    fetchAPI<AccessRequest | null>('/api/access-requests/mine'),

  // Admin: users and access requests.
  listUsers: () => fetchAPI<AppUserListResponse>('/api/admin/users'),

  addUser: (email: string, role: Role) =>
    fetchAPI<AppUser>('/api/admin/users', {
      method: 'POST',
      body: JSON.stringify({ email, role }),
    }),

  updateUser: (
    email: string,
    data: { role?: Role; status?: UserStatus },
  ) =>
    fetchAPI<AppUser>(`/api/admin/users/${encodeURIComponent(email)}`, {
      method: 'PATCH',
      body: JSON.stringify(data),
    }),

  listAccessRequests: (status?: AccessRequestStatus) => {
    const suffix = status ? `?status=${status}` : '';
    return fetchAPI<AccessRequestListResponse>(
      `/api/admin/access-requests${suffix}`,
    );
  },

  approveAccessRequest: (id: string, role: Role) =>
    fetchAPI<AccessRequest>(
      `/api/admin/access-requests/${encodeURIComponent(id)}/approve`,
      { method: 'POST', body: JSON.stringify({ role }) },
    ),

  denyAccessRequest: (id: string) =>
    fetchAPI<AccessRequest>(
      `/api/admin/access-requests/${encodeURIComponent(id)}/deny`,
      { method: 'POST' },
    ),

  // Problems
  listProblems: (params?: { status?: string; domain?: string; origin?: string; limit?: number; offset?: number }) => {
    const searchParams = new URLSearchParams();
    if (params?.status) searchParams.set('status', params.status);
    if (params?.domain) searchParams.set('domain', params.domain);
    if (params?.origin) searchParams.set('origin', params.origin);
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    const query = searchParams.toString();
    return fetchAPI<ProblemListResponse>(`/api/problems${query ? `?${query}` : ''}`);
  },

  getProblem: (id: string) => fetchAPI<ProblemDetail>(`/api/problems/${id}`),

  updateProblem: (id: string, data: { status?: string; domain?: string; statement?: string }) =>
    fetchAPI<ProblemDetail>(`/api/problems/${id}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    }),

  deleteProblem: (id: string) =>
    fetchAPI<{ deleted: boolean; id: string }>(`/api/problems/${id}`, { method: 'DELETE' }),

  // Papers
  listPapers: (params?: { limit?: number; offset?: number }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    const query = searchParams.toString();
    return fetchAPI<PaperListResponse>(`/api/papers${query ? `?${query}` : ''}`);
  },

  getPaper: (doi: string) => fetchAPI<PaperDetail>(`/api/papers/${encodeURIComponent(doi)}`),

  getPaperProblems: (doi: string, params?: { limit?: number; offset?: number }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    const query = searchParams.toString();
    return fetchAPI<ProblemListResponse>(
      `/api/papers/${encodeURIComponent(doi)}/problems${query ? `?${query}` : ''}`
    );
  },

  // Search
  search: (query: string, options?: { domain?: string; status?: string; top_k?: number }) =>
    fetchAPI<SearchResponse>('/api/search', {
      method: 'POST',
      body: JSON.stringify({
        query,
        domain: options?.domain,
        status: options?.status,
        top_k: options?.top_k || 20,
      }),
    }),

  // Extraction
  extract: (data: { url?: string; text?: string; title?: string; doi?: string; authors?: string[] }) =>
    fetchAPI<ExtractResponse>('/api/extract', {
      method: 'POST',
      body: JSON.stringify(data),
    }),

  // Graph
  getGraph: (params?: { limit?: number; domain?: string; include_papers?: boolean }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.domain) searchParams.set('domain', params.domain);
    if (params?.include_papers !== undefined) searchParams.set('include_papers', String(params.include_papers));
    const query = searchParams.toString();
    return fetchAPI<GraphResponse>(`/api/graph${query ? `?${query}` : ''}`);
  },

  getNeighbors: (nodeId: string, depth?: number) => {
    const searchParams = new URLSearchParams();
    if (depth) searchParams.set('depth', String(depth));
    const query = searchParams.toString();
    return fetchAPI<GraphResponse>(`/api/graph/neighbors/${encodeURIComponent(nodeId)}${query ? `?${query}` : ''}`);
  },

  // Topics
  getTopic: (id: string) => fetchAPI<TopicDetail>(`/api/topics/${encodeURIComponent(id)}`),

  getTopicProblems: (id: string, params?: { include_subtopics?: boolean; limit?: number }) => {
    const searchParams = new URLSearchParams();
    if (params?.include_subtopics !== undefined) {
      searchParams.set('include_subtopics', String(params.include_subtopics));
    }
    if (params?.limit) searchParams.set('limit', String(params.limit));
    const query = searchParams.toString();
    return fetchAPI<TopicProblemsResponse>(
      `/api/topics/${encodeURIComponent(id)}/problems${query ? `?${query}` : ''}`
    );
  },

  // Nightly runs
  listRuns: (params?: { limit?: number; cursor?: string }) => {
    const searchParams = new URLSearchParams();
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.cursor) searchParams.set('cursor', params.cursor);
    const query = searchParams.toString();
    return fetchAPI<PipelineRunListResponse>(`/api/runs${query ? `?${query}` : ''}`);
  },

  getRun: (runId: string) => fetchAPI<PipelineRun>(`/api/runs/${encodeURIComponent(runId)}`),

  // Review queue (nightly P2)
  listReview: (params?: {
    status?: string;
    type?: string;
    run_id?: string;
    limit?: number;
    offset?: number;
  }) => {
    const searchParams = new URLSearchParams();
    if (params?.status) searchParams.set('status', params.status);
    if (params?.type) searchParams.set('type', params.type);
    if (params?.run_id) searchParams.set('run_id', params.run_id);
    if (params?.limit) searchParams.set('limit', String(params.limit));
    if (params?.offset) searchParams.set('offset', String(params.offset));
    const query = searchParams.toString();
    return fetchAPI<ReviewItemListResponse>(`/api/review${query ? `?${query}` : ''}`);
  },

  getReview: (id: string) =>
    fetchAPI<ReviewItemDetail>(`/api/review/${encodeURIComponent(id)}`),

  decideReview: (id: string, decision: 'approve' | 'reject', note?: string) =>
    fetchAPI<ReviewItemDetail>(`/api/review/${encodeURIComponent(id)}`, {
      method: 'POST',
      body: JSON.stringify({ decision, note: note || null }),
    }),

  // Research-progression cycle gates
  listResearchCycles: (limit?: number) => {
    const searchParams = new URLSearchParams();
    if (limit) searchParams.set('limit', String(limit));
    const query = searchParams.toString();
    return fetchAPI<ResearchCycleListResponse>(`/api/research/cycles${query ? `?${query}` : ''}`);
  },

  getResearchCycle: (cycleId: string) =>
    fetchAPI<ResearchCycle>(`/api/research/cycles/${encodeURIComponent(cycleId)}`),

  listPendingGates: () => fetchAPI<PendingResearchGateListResponse>('/api/research/gates'),

  getGateAgreement: (params?: { gate?: string; since?: string; last_n?: number }) => {
    const searchParams = new URLSearchParams();
    if (params?.gate) searchParams.set('gate', params.gate);
    if (params?.since) searchParams.set('since', params.since);
    if (params?.last_n) searchParams.set('last_n', String(params.last_n));
    const query = searchParams.toString();
    return fetchAPI<ResearchAgreementResponse>(
      `/api/research/agreement${query ? `?${query}` : ''}`
    );
  },

  decideGate: (
    cycleId: string,
    workflowRunId: string,
    data: { gate: string; decision: 'approve' | 'reject' | 'edit'; note?: string; edited_data?: Record<string, unknown> }
  ) =>
    fetchAPI<ResearchCycle>(
      `/api/research/gates/${encodeURIComponent(cycleId)}/${encodeURIComponent(workflowRunId)}`,
      {
        method: 'POST',
        body: JSON.stringify(data),
      }
    ),

  // Workflows
  startWorkflow: (params?: { domain_filter?: string; status_filter?: string; max_problems?: number }) =>
    fetchAPI<StartWorkflowResponse>('/api/agents/workflows', {
      method: 'POST',
      body: JSON.stringify(params || {}),
    }),

  listWorkflows: (params?: { include_tagged?: boolean; tag?: string }) => {
    const query = new URLSearchParams();
    if (params?.include_tagged) query.set('include_tagged', 'true');
    if (params?.tag) query.set('tag', params.tag);
    const suffix = query.toString() ? `?${query.toString()}` : '';
    return fetchAPI<WorkflowStatus[]>(`/api/agents/workflows${suffix}`);
  },

  getWorkflow: (runId: string) => fetchAPI<WorkflowState>(`/api/agents/workflows/${runId}`),

  submitCheckpoint: (runId: string, checkpointType: string, decision: string, feedback?: string, editedData?: Record<string, unknown>) =>
    fetchAPI<WorkflowState>(`/api/agents/workflows/${runId}/checkpoints/${checkpointType}`, {
      method: 'POST',
      body: JSON.stringify({ decision, feedback: feedback || '', edited_data: editedData }),
    }),

  retryEvaluation: (runId: string) =>
    fetchAPI<WorkflowState>(`/api/agents/workflows/${runId}/evaluation/retry`, {
      method: 'POST',
    }),

  retryStep: (runId: string) =>
    fetchAPI<WorkflowState>(`/api/agents/workflows/${runId}/retry`, {
      method: 'POST',
    }),

  cancelWorkflow: (runId: string) =>
    fetchAPI<{ status: string; run_id: string }>(`/api/agents/workflows/${runId}`, { method: 'DELETE' }),
};
