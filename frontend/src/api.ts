import type {
  AgentRun,
  AgentState,
  ApprovalCheckpoint,
  ApprovalRecord,
  AttemptRecord,
  CreateRunInput,
  ExecutionState,
  ListRunsResponse,
  PlanStep,
  Repository,
  ReviewResult,
  RunExecution,
  RunRecord,
  RunStats,
  RunStatus,
  TestResult,
  TimelineEvent,
} from "./types";

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "");

class ApiError extends Error {
  constructor(message: string, readonly status?: number) {
    super(message);
    this.name = "ApiError";
  }
}

type JsonRecord = Record<string, unknown>;

function record(value: unknown): JsonRecord {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? (value as JsonRecord) : {};
}

function array(value: unknown): unknown[] {
  return Array.isArray(value) ? value : [];
}

function str(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function optionalStr(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined;
}

function num(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function bool(value: unknown, fallback = false): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function pick(source: JsonRecord, ...keys: string[]): unknown {
  for (const key of keys) if (source[key] !== undefined) return source[key];
  return undefined;
}

const runStatuses = new Set<RunStatus>([
  "created", "queued", "pending", "planning", "awaiting_approval", "approved", "developing", "applying", "testing", "reviewing",
  "reporting", "completed", "failed", "rejected", "cancelled", "unknown",
]);

const agentStates = new Set<AgentState>(["pending", "running", "completed", "failed", "waiting", "skipped", "unknown"]);
const approvalCheckpoints = new Set<ApprovalCheckpoint>(["plan", "diff", "reviewer_confirmation"]);
const executionStates = new Set<ExecutionState>(["queued", "leased", "running", "backoff", "idle", "unknown"]);

function normalizeRunStatus(value: unknown): RunStatus {
  const raw = str(value, "unknown").toLowerCase().replaceAll("-", "_") as RunStatus;
  return runStatuses.has(raw) ? raw : "unknown";
}

function normalizeAgentState(value: unknown): AgentState {
  const raw = str(value, "unknown").toLowerCase().replaceAll("-", "_");
  if (raw === "succeeded" || raw === "success") return "completed";
  if (raw === "in_progress") return "running";
  return agentStates.has(raw as AgentState) ? raw as AgentState : "unknown";
}

function normalizeApprovalCheckpoint(value: unknown): ApprovalCheckpoint | undefined {
  const raw = str(value).toLowerCase().replaceAll("-", "_") as ApprovalCheckpoint;
  return approvalCheckpoints.has(raw) ? raw : undefined;
}

function normalizeAgent(value: unknown, index: number): AgentRun {
  const source = record(value);
  const startedAt = optionalStr(pick(source, "started_at", "startedAt"));
  const finishedAt = optionalStr(pick(source, "finished_at", "finishedAt"));
  const measuredElapsed = startedAt && finishedAt ? new Date(finishedAt).getTime() - new Date(startedAt).getTime() : undefined;
  return {
    id: str(pick(source, "id", "agent_id"), `agent-${index}`),
    name: str(pick(source, "name", "agent_name", "role"), `Agent ${index + 1}`),
    role: str(pick(source, "role", "agent_type", "name"), "agent"),
    state: normalizeAgentState(pick(source, "state", "status")),
    attempts: num(pick(source, "attempts", "attempt_count")) ?? 0,
    elapsedMs: num(pick(source, "elapsed_ms", "elapsedMs", "duration_ms")) ?? (measuredElapsed !== undefined && Number.isFinite(measuredElapsed) && measuredElapsed >= 0 ? measuredElapsed : undefined),
    latestMessage: optionalStr(pick(source, "latest_message", "latestMessage", "message", "error")),
    startedAt,
    finishedAt,
  };
}

function normalizePlanStep(value: unknown, index: number): PlanStep {
  const source = record(value);
  const rawStatus = pick(source, "status", "state");
  return {
    id: str(pick(source, "id", "step_id"), `step-${index + 1}`),
    title: str(pick(source, "title", "name", "task"), `步骤 ${index + 1}`),
    description: optionalStr(pick(source, "description", "details")),
    status: rawStatus === undefined ? "pending" : normalizeAgentState(rawStatus),
    dependsOn: array(pick(source, "depends_on", "dependsOn", "dependencies")).map((item) => str(item)).filter(Boolean),
  };
}

function normalizeEvent(value: unknown, index: number): TimelineEvent {
  const source = record(value);
  const level = str(source.level) as TimelineEvent["level"];
  const rawId = pick(source, "id", "event_id");
  return {
    id: typeof rawId === "string" || typeof rawId === "number" ? String(rawId) : `event-${index}`,
    sequence: num(pick(source, "sequence", "seq")) ?? index + 1,
    timestamp: optionalStr(pick(source, "timestamp", "created_at", "createdAt", "occurred_at")),
    agent: optionalStr(pick(source, "agent", "agent_name", "actor")),
    stage: optionalStr(pick(source, "stage", "node")),
    type: str(pick(source, "type", "event_type", "kind"), "event"),
    message: str(pick(source, "message", "detail", "description"), "未提供事件详情"),
    level: ["info", "success", "warning", "error"].includes(level ?? "") ? level : undefined,
    payload: Object.keys(record(source.payload)).length ? record(source.payload) : undefined,
    attemptId: optionalStr(pick(source, "attempt_id", "attemptId")),
  };
}

function normalizeExecution(value: unknown): RunExecution | undefined {
  const source = record(value);
  if (Object.keys(source).length === 0) return undefined;
  const rawState = str(source.state, "unknown").toLowerCase() as ExecutionState;
  return {
    state: executionStates.has(rawState) ? rawState : "unknown",
    attemptId: optionalStr(pick(source, "attempt_id", "attemptId")),
    node: optionalStr(source.node),
    leaseExpiresAt: optionalStr(pick(source, "lease_expires_at", "leaseExpiresAt")),
    resumed: bool(source.resumed),
  };
}

function normalizeAttempt(value: unknown, index: number): AttemptRecord {
  const source = record(value);
  return {
    id: str(source.id, `attempt-${index + 1}`),
    node: str(source.node, "unknown"),
    attemptNo: num(pick(source, "attempt_no", "attemptNo")) ?? index + 1,
    trigger: str(source.trigger, "unknown"),
    status: str(source.status, "unknown"),
    checkpointBefore: optionalStr(pick(source, "checkpoint_before", "checkpointBefore")),
    checkpointAfter: optionalStr(pick(source, "checkpoint_after", "checkpointAfter")),
    providerMode: optionalStr(pick(source, "provider_mode", "providerMode")),
    model: optionalStr(source.model),
    promptVersion: optionalStr(pick(source, "prompt_version", "promptVersion")),
    schemaVersion: optionalStr(pick(source, "schema_version", "schemaVersion")),
    startedAt: optionalStr(pick(source, "started_at", "startedAt")),
    finishedAt: optionalStr(pick(source, "finished_at", "finishedAt")),
    error: optionalStr(source.error),
  };
}

function normalizeApproval(value: unknown, index: number): ApprovalRecord | undefined {
  const source = record(value);
  const checkpoint = normalizeApprovalCheckpoint(source.checkpoint);
  if (!checkpoint) return undefined;
  const rawId = source.id;
  const decision = str(source.decision).toLowerCase();
  return {
    id: typeof rawId === "string" || typeof rawId === "number" ? String(rawId) : `approval-${index + 1}`,
    checkpoint,
    artifactId: num(pick(source, "artifact_id", "artifactId")),
    artifactSha256: optionalStr(pick(source, "artifact_sha256", "artifactSha256")),
    decision: decision === "approved" || decision === "rejected" ? decision : "unknown",
    note: optionalStr(source.note),
    decidedAt: optionalStr(pick(source, "decided_at", "decidedAt")),
  };
}

function normalizeTest(value: unknown, index: number): TestResult {
  const source = record(value);
  const commandValue = pick(source, "command", "name");
  const rawStatus = str(pick(source, "status", "result"), "unknown").toLowerCase();
  const status = (["passed", "failed", "timed_out", "skipped"].includes(rawStatus) ? rawStatus : "unknown") as TestResult["status"];
  return {
    id: str(source.id, `test-${index}`),
    command: Array.isArray(commandValue) ? commandValue.map((part) => str(part)).filter(Boolean).join(" ") : str(commandValue, "未记录命令"),
    status,
    exitCode: num(pick(source, "exit_code", "exitCode")),
    durationMs: num(pick(source, "duration_ms", "elapsed_ms", "durationMs")),
    output: optionalStr(pick(source, "output", "stdout", "summary")),
  };
}

function normalizeReview(value: unknown): ReviewResult | undefined {
  const source = record(value);
  if (Object.keys(source).length === 0) return undefined;
  const raw = str(pick(source, "verdict", "decision", "status"), "unknown").toLowerCase();
  const verdict = (["approved", "changes_requested", "human_confirmation"].includes(raw) ? raw : "unknown") as ReviewResult["verdict"];
  return {
    verdict,
    summary: optionalStr(pick(source, "summary", "reason", "conclusion")),
    blockers: array(pick(source, "blockers", "blocking_issues")).map((item) => str(item)).filter(Boolean),
    risks: array(pick(source, "risks", "security_findings", "warnings")).map((item) => str(item)).filter(Boolean),
  };
}

function normalizeStats(value: unknown): RunStats {
  const source = record(value);
  const usage = record(pick(source, "token_usage", "usage"));
  const inputTokens = num(pick(source, "input_tokens", "inputTokens")) ?? num(pick(usage, "input_tokens", "prompt_tokens"));
  const outputTokens = num(pick(source, "output_tokens", "outputTokens")) ?? num(pick(usage, "output_tokens", "completion_tokens"));
  return {
    elapsedMs: num(pick(source, "elapsed_ms", "duration_ms", "elapsedMs")),
    modelCalls: num(pick(source, "model_calls", "modelCalls", "call_count")),
    inputTokens,
    outputTokens,
    totalTokens: num(pick(source, "total_tokens", "totalTokens")) ?? (inputTokens !== undefined || outputTokens !== undefined ? (inputTokens ?? 0) + (outputTokens ?? 0) : undefined),
  };
}

export function normalizeRun(value: unknown): RunRecord {
  const source = record(value);
  const artifactItems = array(source.artifacts).map(record);
  const artifactContent = (kind: string): unknown => {
    const artifact = [...artifactItems].reverse().find((item) => str(item.kind) === kind);
    return artifact?.content;
  };
  const legacyArtifacts = record(source.artifacts);
  const planContent = record(artifactContent("plan"));
  const patchArtifact = [...artifactItems].reverse().find((item) => str(item.kind) === "patch");
  const patchContent = patchArtifact?.content;
  const patchObject = record(patchContent);
  const testContent = artifactContent("test_result");
  const reviewContent = artifactContent("review");
  const metadata = record(source.metadata);
  const statsSource = pick(source, "stats", "statistics", "metrics") ?? metadata;
  return {
    id: str(pick(source, "id", "run_id"), "unknown"),
    title: optionalStr(source.title),
    requirement: str(pick(source, "requirement", "prompt", "request", "description"), ""),
    repositoryId: optionalStr(pick(source, "repository", "repository_id", "repositoryId", "repo_id")),
    repositoryName: optionalStr(pick(source, "repository_name", "repositoryName", "repo_name")),
    acceptanceCriteria: (() => {
      const criteria = pick(source, "acceptance_criteria", "acceptanceCriteria");
      return Array.isArray(criteria) ? criteria.map((item) => str(item)).filter(Boolean).join("\n") : optionalStr(criteria);
    })(),
    status: normalizeRunStatus(pick(source, "status", "state")),
    currentStage: optionalStr(pick(source, "current_node", "current_stage", "currentStage", "stage")),
    createdAt: optionalStr(pick(source, "created_at", "createdAt")),
    updatedAt: optionalStr(pick(source, "updated_at", "updatedAt")),
    demoMode: bool(pick(source, "demo_mode", "demoMode", "simulated"), str(source.provider_mode).toLowerCase().startsWith("demo")),
    approvalRequired: bool(pick(source, "approval_required", "approvalRequired"), normalizeRunStatus(pick(source, "status", "state")) === "awaiting_approval"),
    approvalCheckpoint: normalizeApprovalCheckpoint(pick(source, "approval_checkpoint", "approvalCheckpoint")),
    execution: normalizeExecution(source.execution),
    agents: array(pick(source, "agents", "agent_runs", "agent_states")).map((item, index) => {
      const agent = record(item);
      return normalizeAgent({ ...agent, id: pick(agent, "id", "name"), role: pick(agent, "role", "name"), attempts: pick(agent, "attempts", "attempt") }, index);
    }),
    plan: array(pick(source, "plan", "steps", "tasks") ?? planContent.steps).map(normalizePlanStep),
    events: array(pick(source, "events", "timeline", "logs")).map(normalizeEvent),
    attempts: array(source.attempts).map(normalizeAttempt),
    approvals: array(source.approvals).map(normalizeApproval).filter((item): item is ApprovalRecord => item !== undefined),
    patch: optionalStr(pick(source, "patch", "diff") ?? pick(patchObject, "diff", "patch") ?? patchContent ?? pick(legacyArtifacts, "patch", "diff")),
    patchArtifactId: num(patchArtifact?.id),
    patchArtifactSha256: optionalStr(pick(patchArtifact ?? {}, "content_sha256", "contentSha256")),
    approvedPatchArtifactId: num(pick(source, "approved_patch_artifact_id", "approvedPatchArtifactId")),
    tests: (() => {
      const explicit = pick(source, "tests", "test_results") ?? legacyArtifacts.tests;
      if (explicit !== undefined) return array(explicit).map(normalizeTest);
      if (Array.isArray(testContent)) return testContent.map(normalizeTest);
      const nested = record(testContent);
      const results = pick(nested, "results", "tests", "commands");
      return results !== undefined ? array(results).map(normalizeTest) : Object.keys(nested).length ? [normalizeTest(nested, 0)] : [];
    })(),
    review: normalizeReview(pick(source, "review", "reviewer_result", "review_result") ?? reviewContent ?? legacyArtifacts.review),
    stats: normalizeStats(statsSource),
    error: optionalStr(pick(source, "error", "error_message")),
    retryFrom: optionalStr(pick(source, "failed_node", "retry_from", "retryFrom", "failed_stage")),
  };
}

async function request(path: string, init?: RequestInit): Promise<unknown> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...init?.headers },
    });
  } catch {
    throw new ApiError(`无法连接 RepoPilot API（${API_BASE_URL}）。请确认后端已启动。`);
  }
  const text = await response.text();
  let body: unknown;
  try { body = text ? JSON.parse(text) : undefined; } catch { body = text; }
  if (!response.ok) {
    const details = record(body);
    throw new ApiError(str(pick(details, "detail", "message", "error"), `请求失败（HTTP ${response.status}）`), response.status);
  }
  return body;
}

export async function createRun(input: CreateRunInput): Promise<RunRecord> {
  const acceptanceCriteria = (input.acceptanceCriteria ?? "")
    .split("\n")
    .map((line) => line.trim().replace(/^[-*•]\s*/, ""))
    .filter(Boolean);
  const body = await request("/api/runs", {
    method: "POST",
    body: JSON.stringify({
      requirement: input.requirement,
      repository: input.repositoryId,
      acceptance_criteria: acceptanceCriteria,
    }),
  });
  return normalizeRun(body);
}

export async function listRepositories(): Promise<Repository[]> {
  const body = await request("/api/repositories");
  return array(body).flatMap((value): Repository[] => {
    const source = record(value);
    const id = str(source.id);
    const backend = str(source.backend);
    if (!id || (backend !== "copy" && backend !== "git_worktree")) return [];
    const allowedCapabilities = new Set<Repository["capabilities"][number]>(["isolated_copy", "pinned_worktree", "container_test"]);
    return [{
      id,
      backend,
      pinnedCommit: optionalStr(pick(source, "pinned_commit", "pinnedCommit")),
      capabilities: array(source.capabilities)
        .map((capability) => str(capability))
        .filter((capability): capability is Repository["capabilities"][number] => allowedCapabilities.has(capability as Repository["capabilities"][number])),
    }];
  });
}

export async function listRuns(): Promise<ListRunsResponse> {
  const body = await request("/api/runs");
  const source = record(body);
  const items = Array.isArray(body) ? body : array(pick(source, "items", "runs", "data"));
  return { items: items.map(normalizeRun) };
}

export async function getRun(id: string): Promise<RunRecord> {
  return normalizeRun(await request(`/api/runs/${encodeURIComponent(id)}`));
}

export function openRunEventStream(id: string, after: number): EventSource {
  const sequence = Math.max(0, Math.floor(after));
  return new EventSource(`${API_BASE_URL}/api/runs/${encodeURIComponent(id)}/events/stream?after=${sequence}`);
}

export function getRunEventSequence(event: MessageEvent<string>): number | undefined {
  let payload: unknown;
  try { payload = JSON.parse(event.data); } catch { payload = undefined; }
  const source = record(payload);
  const nestedEvent = record(source.event);
  const fromPayload = num(pick(source, "sequence", "seq")) ?? num(pick(nestedEvent, "sequence", "seq"));
  if (fromPayload !== undefined) return fromPayload;
  const fromEventId = Number(event.lastEventId);
  return event.lastEventId && Number.isFinite(fromEventId) ? fromEventId : undefined;
}

async function runAction(id: string, action: "approve" | "reject" | "retry", payload?: JsonRecord): Promise<RunRecord> {
  const body = await request(`/api/runs/${encodeURIComponent(id)}/${action}`, {
    method: "POST",
    body: JSON.stringify(payload ?? {}),
  });
  if (body === undefined || Object.keys(record(body)).length === 0) return getRun(id);
  return normalizeRun(body);
}

export const approveRun = (id: string, checkpoint: ApprovalCheckpoint, note?: string) => runAction(id, "approve", { checkpoint, ...(note ? { note } : {}) });
export const rejectRun = (id: string, checkpoint: ApprovalCheckpoint, note?: string) => runAction(id, "reject", { checkpoint, ...(note ? { note } : {}) });
export const retryRun = (id: string, fromStage?: string) => runAction(id, "retry", fromStage ? { from_node: fromStage } : undefined);

export { API_BASE_URL, ApiError };
