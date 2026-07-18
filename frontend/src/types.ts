export type RunStatus =
  | "created"
  | "queued"
  | "pending"
  | "planning"
  | "awaiting_approval"
  | "approved"
  | "developing"
  | "applying"
  | "testing"
  | "reviewing"
  | "reporting"
  | "completed"
  | "failed"
  | "rejected"
  | "cancelled"
  | "unknown";

export type AgentState = "pending" | "running" | "completed" | "failed" | "waiting" | "skipped" | "unknown";

export type ApprovalCheckpoint = "plan" | "diff" | "reviewer_confirmation";

export type ExecutionState = "queued" | "leased" | "running" | "backoff" | "idle" | "unknown";

export type LiveUpdateMode = "connecting" | "live" | "fallback" | "closed";

export interface CreateRunInput {
  requirement: string;
  repositoryId: string;
  acceptanceCriteria?: string;
}

export interface Repository {
  id: string;
  backend: "copy" | "git_worktree";
  pinnedCommit?: string;
  capabilities: Array<"isolated_copy" | "pinned_worktree" | "container_test">;
}

export interface AgentRun {
  id: string;
  name: string;
  role: string;
  state: AgentState;
  attempts: number;
  elapsedMs?: number;
  latestMessage?: string;
  startedAt?: string;
  finishedAt?: string;
}

export interface PlanStep {
  id: string;
  title: string;
  description?: string;
  status: AgentState;
  dependsOn: string[];
}

export interface TimelineEvent {
  id: string;
  sequence: number;
  timestamp?: string;
  agent?: string;
  stage?: string;
  type: string;
  message: string;
  level?: "info" | "success" | "warning" | "error";
  payload?: Record<string, unknown>;
  attemptId?: string;
}

export interface RunExecution {
  state: ExecutionState;
  attemptId?: string;
  node?: string;
  leaseExpiresAt?: string;
  resumed: boolean;
}

export interface AttemptRecord {
  id: string;
  node: string;
  attemptNo: number;
  trigger: string;
  status: string;
  checkpointBefore?: string;
  checkpointAfter?: string;
  providerMode?: string;
  model?: string;
  promptVersion?: string;
  schemaVersion?: string;
  startedAt?: string;
  finishedAt?: string;
  error?: string;
}

export interface ApprovalRecord {
  id: string;
  checkpoint: ApprovalCheckpoint;
  artifactId?: number;
  artifactSha256?: string;
  decision: "approved" | "rejected" | "unknown";
  note?: string;
  decidedAt?: string;
}

export interface TestResult {
  id: string;
  command: string;
  status: "passed" | "failed" | "timed_out" | "skipped" | "unknown";
  exitCode?: number;
  durationMs?: number;
  output?: string;
}

export interface ReviewResult {
  verdict: "approved" | "changes_requested" | "human_confirmation" | "unknown";
  summary?: string;
  blockers: string[];
  risks: string[];
}

export interface RunStats {
  elapsedMs?: number;
  modelCalls?: number;
  inputTokens?: number;
  outputTokens?: number;
  totalTokens?: number;
}

export interface RunRecord {
  id: string;
  title?: string;
  requirement: string;
  repositoryId?: string;
  repositoryName?: string;
  acceptanceCriteria?: string;
  status: RunStatus;
  currentStage?: string;
  createdAt?: string;
  updatedAt?: string;
  demoMode: boolean;
  approvalRequired: boolean;
  approvalCheckpoint?: ApprovalCheckpoint;
  execution?: RunExecution;
  agents: AgentRun[];
  plan: PlanStep[];
  events: TimelineEvent[];
  attempts: AttemptRecord[];
  approvals: ApprovalRecord[];
  patch?: string;
  patchArtifactId?: number;
  patchArtifactSha256?: string;
  approvedPatchArtifactId?: number;
  tests: TestResult[];
  review?: ReviewResult;
  stats: RunStats;
  error?: string;
  retryFrom?: string;
}

export interface ListRunsResponse {
  items: RunRecord[];
}
