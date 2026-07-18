import { FormEvent, ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { API_BASE_URL, approveRun, createRun, getRun, getRunEventSequence, listRepositories, listRuns, openRunEventStream, rejectRun, retryRun } from "./api";
import type { AgentRun, AgentState, ApprovalCheckpoint, CreateRunInput, LiveUpdateMode, PlanStep, Repository, RunExecution, RunRecord, RunStatus, TestResult } from "./types";

const ACTIVE_STATUSES = new Set<RunStatus>(["created", "queued", "pending", "planning", "approved", "developing", "applying", "testing", "reviewing", "reporting"]);
const TERMINAL_STATUSES = new Set<RunStatus>(["completed", "failed", "rejected", "cancelled"]);
const ACTIVE_EXECUTION_STATES = new Set(["queued", "leased", "running", "backoff"]);

const STATUS_LABEL: Record<RunStatus | AgentState, string> = {
  created: "已创建",
  queued: "等待 Worker",
  pending: "等待中",
  planning: "规划中",
  awaiting_approval: "等待批准",
  approved: "已批准",
  developing: "开发中",
  applying: "应用补丁中",
  testing: "测试中",
  reviewing: "审查中",
  reporting: "报告生成中",
  completed: "已完成",
  failed: "失败",
  rejected: "已拒绝",
  cancelled: "已取消",
  running: "执行中",
  waiting: "等待中",
  skipped: "已跳过",
  unknown: "状态未知",
};

const ROLE_LABEL: Record<string, string> = {
  planner: "Planner Agent",
  developer: "Developer Agent",
  test: "Test Agent",
  tester: "Test Agent",
  reviewer: "Reviewer Agent",
  reporter: "Reporter Agent",
};

const WORKER_LABEL: Record<RunExecution["state"], string> = {
  queued: "等待 Worker",
  leased: "Worker 已领取",
  running: "Worker 执行中",
  backoff: "Worker 等待重试",
  idle: "Worker 空闲",
  unknown: "Worker 状态未知",
};

const APPROVAL_COPY: Record<ApprovalCheckpoint, { eyebrow: string; title: string; description: string; approve: string; reject: string }> = {
  plan: {
    eyebrow: "PLAN APPROVAL",
    title: "批准执行计划",
    description: "批准后后台 Worker 才会调用 Developer 生成精确 Diff；此时不会应用任何代码。",
    approve: "批准计划并生成 Diff",
    reject: "拒绝计划",
  },
  diff: {
    eyebrow: "DIFF APPROVAL",
    title: "批准精确 Diff",
    description: "当前 Diff 会与本次审批记录绑定。只有批准后，系统才会把它应用到隔离运行副本并执行受控测试。",
    approve: "批准 Diff 并执行测试",
    reject: "拒绝 Diff",
  },
  reviewer_confirmation: {
    eyebrow: "REVIEW CONFIRMATION",
    title: "确认 Reviewer 风险",
    description: "Reviewer 请求人工判断。确认后将保留当前风险记录并继续生成最终交付报告。",
    approve: "确认风险并生成报告",
    reject: "拒绝继续",
  },
};

function navigate(path: string) {
  window.history.pushState({}, "", path);
  window.dispatchEvent(new PopStateEvent("popstate"));
}

function formatDate(value?: string) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(date);
}

function formatDuration(ms?: number) {
  if (ms === undefined) return "—";
  if (ms < 1_000) return `${Math.round(ms)} ms`;
  if (ms < 60_000) return `${(ms / 1_000).toFixed(1)} s`;
  return `${Math.floor(ms / 60_000)}m ${Math.round((ms % 60_000) / 1_000)}s`;
}

function formatNumber(value?: number) {
  return value === undefined ? "—" : new Intl.NumberFormat("zh-CN").format(value);
}

function titleForRun(run: RunRecord) {
  return run.title || run.requirement.trim().split("\n")[0] || `运行 ${run.id.slice(0, 8)}`;
}

function approvalCheckpointFor(run: RunRecord): ApprovalCheckpoint | undefined {
  if (run.approvalCheckpoint) return run.approvalCheckpoint;
  if (run.status !== "awaiting_approval") return undefined;
  const node = run.currentStage?.toLowerCase();
  if (node === "reviewer_confirmation") return "reviewer_confirmation";
  if (node === "diff" || node === "diff_approval" || node === "patch_approval") return "diff";
  return "plan";
}

function WorkerIndicator({ execution }: { execution?: RunExecution }) {
  if (!execution) return <span className="worker-indicator worker-unknown"><i aria-hidden="true" /> Worker 状态待同步</span>;
  const details = [execution.node && `节点 ${execution.node}`, execution.attemptId && `Attempt ${execution.attemptId}`, execution.leaseExpiresAt && `租约至 ${formatDate(execution.leaseExpiresAt)}`].filter(Boolean).join(" · ");
  return <span className={`worker-indicator worker-${execution.state}`} title={details || undefined}>
    <i aria-hidden="true" />{WORKER_LABEL[execution.state]}{execution.resumed && <em>已恢复</em>}
  </span>;
}

function LiveUpdateIndicator({ mode }: { mode: LiveUpdateMode }) {
  if (mode === "closed") return null;
  const label = mode === "live" ? "实时事件" : mode === "fallback" ? "轮询降级" : "连接实时事件";
  return <span className={`live-indicator live-${mode}`} title={mode === "fallback" ? "实时连接不可用，已自动恢复状态轮询" : undefined}>
    <i aria-hidden="true" />{label}
  </span>;
}

function statusTone(status: RunStatus | AgentState | TestResult["status"]): string {
  if (["completed", "passed", "approved"].includes(status)) return "success";
  if (["failed", "rejected", "cancelled"].includes(status)) return "danger";
  if (["awaiting_approval", "waiting", "timed_out"].includes(status)) return "warning";
  if (["created", "planning", "developing", "applying", "testing", "reviewing", "reporting", "running"].includes(status)) return "info";
  return "neutral";
}

function StatusBadge({ status, label }: { status: RunStatus | AgentState | TestResult["status"]; label?: string }) {
  return <span className={`status-badge status-${statusTone(status)}`}><span className="status-dot" aria-hidden="true" />{label ?? STATUS_LABEL[status as RunStatus] ?? status}</span>;
}

function StateView({ title, children, tone = "empty" }: { title: string; children?: ReactNode; tone?: "empty" | "error" | "loading" }) {
  return <div className={`state-view state-${tone}`} role={tone === "error" ? "alert" : undefined}>
    <span className="state-mark" aria-hidden="true">{tone === "error" ? "!" : tone === "loading" ? "···" : "—"}</span>
    <strong>{title}</strong>
    {children && <div className="state-detail">{children}</div>}
  </div>;
}

function AppShell({ children, runs, runsError, refreshRuns }: { children: ReactNode; runs: RunRecord[]; runsError?: string; refreshRuns: () => void }) {
  return <div className="app-shell">
    <aside className="sidebar">
      <button className="brand" onClick={() => navigate("/")} aria-label="返回 RepoPilot 首页">
        <span className="brand-mark">RP</span>
        <span><strong>RepoPilot</strong><small>Agent Delivery Console</small></span>
      </button>
      <button className="button primary new-run" onClick={() => navigate("/runs/new")}><span aria-hidden="true">＋</span> 新建任务</button>
      <nav className="run-nav" aria-label="最近运行">
        <div className="nav-heading"><span>最近运行</span><button onClick={refreshRuns} className="text-button" aria-label="刷新运行列表">刷新</button></div>
        {runsError ? <p className="nav-message error-text">{runsError}</p> : runs.length === 0 ? <p className="nav-message">暂无运行记录</p> : runs.slice(0, 12).map((run) => (
          <button key={run.id} className={`run-link ${window.location.pathname === `/runs/${run.id}` ? "active" : ""}`} onClick={() => navigate(`/runs/${run.id}`)}>
            <span className={`nav-dot tone-${statusTone(run.status)}`} aria-hidden="true" />
            <span className="run-link-copy"><strong>{titleForRun(run)}</strong><small>{formatDate(run.updatedAt || run.createdAt)}</small></span>
          </button>
        ))}
      </nav>
      <div className="environment">
        <span><i aria-hidden="true" /> 本地环境</span>
        <code title={API_BASE_URL}>{API_BASE_URL.replace(/^https?:\/\//, "")}</code>
      </div>
    </aside>
    <main className="main-content">{children}</main>
  </div>;
}

function NewRunPage({ onCreated }: { onCreated: (run: RunRecord) => void }) {
  const [form, setForm] = useState<CreateRunInput>({ requirement: "", repositoryId: "sample_repo", acceptanceCriteria: "" });
  const [repositories, setRepositories] = useState<Repository[]>([]);
  const [repositoriesLoading, setRepositoriesLoading] = useState(true);
  const [repositoriesError, setRepositoriesError] = useState<string>();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string>();

  const loadRepositories = useCallback(async () => {
    setRepositoriesLoading(true);
    setRepositoriesError(undefined);
    try {
      const items = await listRepositories();
      setRepositories(items);
      setForm((current) => ({
        ...current,
        repositoryId: items.some((repository) => repository.id === "sample_repo")
          ? "sample_repo"
          : items[0]?.id ?? "",
      }));
    } catch (reason) {
      setRepositories([]);
      setRepositoriesError(reason instanceof Error ? reason.message : "加载仓库目录失败。");
    } finally {
      setRepositoriesLoading(false);
    }
  }, []);

  useEffect(() => { void loadRepositories(); }, [loadRepositories]);

  const selectedRepository = repositories.find((repository) => repository.id === form.repositoryId);
  const repositoryReady = !repositoriesLoading && !repositoriesError && repositories.length > 0 && selectedRepository !== undefined;

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!form.requirement.trim()) { setError("请填写开发需求。"); return; }
    if (!repositoryReady) { setError("请先加载并选择可用的安全仓库。"); return; }
    setSubmitting(true); setError(undefined);
    try { onCreated(await createRun({ ...form, requirement: form.requirement.trim(), acceptanceCriteria: form.acceptanceCriteria?.trim() })); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "创建运行失败。"); }
    finally { setSubmitting(false); }
  }

  return <div className="page narrow-page">
    <header className="page-header">
      <div><p className="eyebrow">NEW WORKFLOW RUN</p><h1>把需求转成交付证据</h1><p>Planner 会先分析需求和所选仓库。执行计划与精确 Diff 都必须经过人工批准。</p></div>
      <span className="safety-chip"><span aria-hidden="true">◇</span> 受控仓库目录</span>
    </header>
    <form className="create-form panel" onSubmit={submit}>
      <div className="form-section">
        <label htmlFor="requirement">开发需求 <span aria-hidden="true">*</span></label>
        <textarea id="requirement" rows={8} required value={form.requirement} onChange={(e) => setForm({ ...form, requirement: e.target.value })} placeholder="例如：为任务 API 增加按状态筛选，并补充参数校验和测试。" />
        <p className="field-help">描述目标和期望行为。系统不会把这里的内容当作可直接执行的 Shell 命令。</p>
      </div>
      <div className="form-grid">
        <div className="form-section">
          <label htmlFor="repository">目标仓库</label>
          <select id="repository" value={repositoryReady ? form.repositoryId : ""} disabled={!repositoryReady} aria-describedby="repository-help" onChange={(e) => setForm({ ...form, repositoryId: e.target.value })}>
            {repositoriesLoading && <option value="">正在加载安全仓库…</option>}
            {!repositoriesLoading && repositoriesError && <option value="">仓库目录加载失败</option>}
            {!repositoriesLoading && !repositoriesError && repositories.length === 0 && <option value="">暂无可用仓库</option>}
            {repositories.map((repository) => <option value={repository.id} key={repository.id}>
              {repository.id === "sample_repo" ? "RepoPilot 安全示例仓库" : repository.id}
            </option>)}
          </select>
          <p className={`field-help ${repositoriesError ? "error-text" : ""}`} id="repository-help" role={repositoriesError ? "alert" : "status"}>
            {repositoriesLoading ? "正在从后端加载可用的受控仓库。"
              : repositoriesError ? <><span>{repositoriesError}</span><button className="text-button repository-retry" type="button" onClick={() => void loadRepositories()}>重试</button></>
                : repositories.length === 0 ? "后端尚未配置可用的受控仓库。"
                  : selectedRepository?.backend === "git_worktree" ? `将在锁定提交 ${selectedRepository.pinnedCommit?.slice(0, 12) ?? "未知"} 的隔离 worktree 中运行容器测试。`
                    : "项目自带的安全示例仓库，每次运行使用独立副本。"}
          </p>
        </div>
        <div className="form-section approval-note">
          <span className="approval-icon" aria-hidden="true">✓</span>
          <div><strong>双阶段人工确认</strong><p>先批准计划，再核对精确 Diff；第二次批准后才会应用并测试。</p></div>
        </div>
      </div>
      <div className="form-section">
        <label htmlFor="criteria">验收标准 <span className="optional">可选</span></label>
        <textarea id="criteria" rows={5} value={form.acceptanceCriteria} onChange={(e) => setForm({ ...form, acceptanceCriteria: e.target.value })} placeholder={"例如：\n- GET /tasks?status=done 返回已完成任务\n- 非法状态返回 422\n- 相关 pytest 全部通过"} />
      </div>
      {error && <div className="inline-error" role="alert"><strong>无法创建任务</strong><span>{error}</span></div>}
      <div className="form-actions"><span>创建后自动进入 Planner 阶段</span><button className="button primary" type="submit" disabled={submitting || !repositoryReady}>{submitting ? "正在创建…" : "启动工作流"}<span aria-hidden="true">→</span></button></div>
    </form>
  </div>;
}

const PIPELINE = [
  { key: "planning", name: "Planner", caption: "分析与计划" },
  { key: "plan_gate", name: "Plan Gate", caption: "计划批准" },
  { key: "developing", name: "Developer", caption: "生成 Diff" },
  { key: "diff_gate", name: "Diff Gate", caption: "精确变更批准" },
  { key: "testing", name: "Test", caption: "应用与受控验证" },
  { key: "reviewing", name: "Reviewer", caption: "质量审查" },
  { key: "reporting", name: "Reporter", caption: "交付报告" },
] as const;

function checkpointIndex(checkpoint?: ApprovalCheckpoint) {
  return checkpoint === "plan" ? 1 : checkpoint === "diff" ? 3 : checkpoint === "reviewer_confirmation" ? 5 : -1;
}

function pipelineIndex(run: RunRecord) {
  const approval = approvalCheckpointFor(run);
  if (run.status === "awaiting_approval") return checkpointIndex(approval);
  const rawNode = (run.execution?.node || run.currentStage || run.status).toLowerCase();
  const node = rawNode === "planner" || rawNode === "planning" ? "planning"
    : rawNode === "approval" || rawNode === "plan" || rawNode === "plan_gate" ? "plan_gate"
      : rawNode === "developer" || rawNode === "developing" ? "developing"
        : rawNode === "diff" || rawNode === "diff_approval" || rawNode === "patch_approval" ? "diff_gate"
          : rawNode === "test" || rawNode === "testing" || rawNode === "applying" ? "testing"
            : rawNode === "reviewer" || rawNode === "reviewing" || rawNode === "reviewer_confirmation" ? "reviewing"
              : rawNode === "reporter" || rawNode === "reporting" ? "reporting" : rawNode;
  return PIPELINE.findIndex((item) => item.key === node);
}

function pipelineState(run: RunRecord, index: number): AgentState {
  const current = pipelineIndex(run);
  if (run.status === "completed") return "completed";
  if (run.status === "failed" && (current === index || current < 0)) return index === Math.max(current, 0) ? "failed" : index < Math.max(current, 0) ? "completed" : "pending";
  if (run.status === "rejected") {
    const latestApproval = run.approvals[run.approvals.length - 1];
    const rejectedAt = checkpointIndex(latestApproval?.checkpoint || approvalCheckpointFor(run));
    const failureIndex = rejectedAt >= 0 ? rejectedAt : Math.max(current, 1);
    return index < failureIndex ? "completed" : index === failureIndex ? "failed" : "skipped";
  }
  if (current < 0) return "pending";
  if (index < current) return "completed";
  if (index === current) return run.status === "awaiting_approval" || run.execution?.state === "queued" || run.execution?.state === "backoff" ? "waiting" : "running";
  return "pending";
}

function Pipeline({ run }: { run: RunRecord }) {
  return <section className="panel pipeline-panel" aria-labelledby="pipeline-title">
    <div className="panel-heading"><div><p className="eyebrow">ORCHESTRATION</p><h2 id="pipeline-title">工作流阶段</h2></div><span className="caption">显式状态机 · 最多迭代受限</span></div>
    <div className="pipeline" role="list" aria-label="工作流阶段">
      {PIPELINE.map((stage, index) => { const state = pipelineState(run, index); return <div className={`pipeline-stage stage-${state}`} role="listitem" key={stage.key}>
        <span className="stage-index">{state === "completed" ? "✓" : String(index + 1).padStart(2, "0")}</span>
        <span><strong>{stage.name}</strong><small>{stage.caption}</small></span>
        {index < PIPELINE.length - 1 && <i className="connector" aria-hidden="true" />}
      </div>; })}
    </div>
  </section>;
}

function AgentCards({ agents }: { agents: AgentRun[] }) {
  if (!agents.length) return <StateView title="Agent 状态尚未返回">工作流启动后，这里会显示每个 Agent 的尝试次数、耗时和最新消息。</StateView>;
  return <div className="agent-grid">{agents.map((agent) => <article className="agent-card" key={agent.id}>
    <div className="agent-card-top"><div className="agent-icon" aria-hidden="true">{agent.role.slice(0, 1).toUpperCase()}</div><StatusBadge status={agent.state} /></div>
    <h3>{ROLE_LABEL[agent.role.toLowerCase()] ?? agent.name}</h3><p className="agent-role">{agent.role}</p>
    <p className="agent-message">{agent.latestMessage || "暂无执行消息"}</p>
    <dl className="agent-meta"><div><dt>尝试</dt><dd>{agent.attempts}</dd></div><div><dt>耗时</dt><dd>{formatDuration(agent.elapsedMs)}</dd></div></dl>
  </article>)}</div>;
}

function PlanView({ plan, runStatus }: { plan: PlanStep[]; runStatus: RunStatus }) {
  if (!plan.length) return <StateView title="执行计划尚未生成">Planner 完成分析后会在这里列出步骤及其依赖关系。</StateView>;
  return <ol className="plan-list">{plan.map((step, index) => <li key={step.id}>
    <span className="plan-index">{index + 1}</span>
    <div className="plan-copy"><div><strong>{step.title}</strong><StatusBadge status={runStatus === "completed" ? "completed" : step.status} /></div>{step.description && <p>{step.description}</p>}{step.dependsOn.length > 0 && <small>依赖：{step.dependsOn.join("、")}</small>}</div>
  </li>)}</ol>;
}

function Timeline({ run, refreshedAt }: { run: RunRecord; refreshedAt?: Date }) {
  if (!run.events.length) return <StateView title="暂无时间线事件">后端尚未保存或返回本次运行的事件。</StateView>;
  return <div className="timeline-wrap">
    <p className="refresh-note" aria-live="polite">{refreshedAt ? `最近刷新 ${refreshedAt.toLocaleTimeString("zh-CN", { hour12: false })}` : "等待刷新"}</p>
    <ol className="timeline">{[...run.events].sort((a, b) => a.sequence - b.sequence || (a.timestamp ?? "").localeCompare(b.timestamp ?? "")).map((event) => <li key={`${event.sequence}-${event.id}`} className={`event-${event.level ?? "info"}`}>
      <time>{formatDate(event.timestamp)}</time><span className="event-marker" aria-hidden="true" /><div><p><strong>{event.agent || event.stage || "Workflow"}</strong><span>{event.type}</span></p><div>{event.message}</div></div>
    </li>)}</ol>
  </div>;
}

function EvidenceView({ run }: { run: RunRecord }) {
  const [tab, setTab] = useState<"diff" | "tests" | "review">("diff");
  useEffect(() => {
    if (run.status === "awaiting_approval" && approvalCheckpointFor(run) === "diff") setTab("diff");
  }, [run.status, run.approvalCheckpoint, run.currentStage]);
  return <section className="panel evidence-panel" aria-labelledby="evidence-title">
    <div className="panel-heading evidence-heading"><div><p className="eyebrow">DELIVERY EVIDENCE</p><h2 id="evidence-title">交付证据</h2></div>
      <div className="tabs" role="tablist" aria-label="交付证据类型">
        <button role="tab" aria-selected={tab === "diff"} onClick={() => setTab("diff")}>代码 Diff</button>
        <button role="tab" aria-selected={tab === "tests"} onClick={() => setTab("tests")}>测试结果 <span>{run.tests.length}</span></button>
        <button role="tab" aria-selected={tab === "review"} onClick={() => setTab("review")}>Reviewer</button>
      </div>
    </div>
    <div className="tab-content" role="tabpanel">
      {tab === "diff" && <>{run.status === "awaiting_approval" && approvalCheckpointFor(run) === "diff" && <div className="diff-approval-notice"><strong>待批准 Diff</strong><span>批准后才会应用到隔离运行副本。{run.patchArtifactId !== undefined && ` Artifact #${run.patchArtifactId}`}{run.patchArtifactSha256 && ` · SHA-256 ${run.patchArtifactSha256.slice(0, 12)}…`}</span></div>}{run.patch ? <pre className="code-block diff-code"><code>{run.patch}</code></pre> : <StateView title="尚未生成补丁">Developer 完成后会展示真实 unified diff；当前没有可展示内容。</StateView>}</>}
      {tab === "tests" && (run.tests.length ? <div className="test-list">{run.tests.map((test) => <article className="test-item" key={test.id}>
        <div className="test-summary"><code>$ {test.command}</code><StatusBadge status={test.status} label={{ passed: "通过", failed: "失败", timed_out: "超时", skipped: "跳过", unknown: "未知" }[test.status]} /></div>
        <dl><div><dt>Exit code</dt><dd>{test.exitCode ?? "—"}</dd></div><div><dt>耗时</dt><dd>{formatDuration(test.durationMs)}</dd></div></dl>
        {test.output && <pre className="code-block test-output"><code>{test.output}</code></pre>}
      </article>)}</div> : <StateView title="尚无测试结果">Test Agent 只会执行白名单命令，实际结果将在这里保存。</StateView>)}
      {tab === "review" && (run.review ? <div className="review-card">
        <div className="review-verdict"><span className={`verdict-icon tone-${statusTone(run.review.verdict === "approved" ? "approved" : run.review.verdict === "changes_requested" ? "failed" : "waiting")}`} aria-hidden="true">{run.review.verdict === "approved" ? "✓" : "!"}</span><div><small>FINAL VERDICT</small><h3>{{ approved: "通过审查", changes_requested: "退回修改", human_confirmation: "需要人工确认", unknown: "结论未知" }[run.review.verdict]}</h3></div></div>
        {run.review.summary && <p className="review-summary">{run.review.summary}</p>}
        <div className="review-columns"><FindingList title="阻塞问题" items={run.review.blockers} empty="无已记录的阻塞问题" tone="danger" /><FindingList title="风险提示" items={run.review.risks} empty="无已记录的风险" tone="warning" /></div>
      </div> : <StateView title="Reviewer 尚未给出结论">审查完成后会显示需求覆盖、风险和最终判定。</StateView>)}
    </div>
  </section>;
}

function FindingList({ title, items, empty, tone }: { title: string; items: string[]; empty: string; tone: string }) {
  return <div className={`finding-list finding-${tone}`}><h4>{title} <span>{items.length}</span></h4>{items.length ? <ul>{items.map((item, index) => <li key={`${index}-${item}`}>{item}</li>)}</ul> : <p>{empty}</p>}</div>;
}

function Stats({ run }: { run: RunRecord }) {
  const stats = [
    ["总耗时", formatDuration(run.stats.elapsedMs)], ["模型调用", formatNumber(run.stats.modelCalls)],
    ["输入 Tokens", formatNumber(run.stats.inputTokens)], ["输出 Tokens", formatNumber(run.stats.outputTokens)], ["总 Tokens", formatNumber(run.stats.totalTokens)],
  ];
  return <section className="panel stats-panel"><div className="panel-heading"><div><p className="eyebrow">RUN METRICS</p><h2>运行统计</h2></div></div><dl className="stats-grid">{stats.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>{run.demoMode && <p className="simulation-note"><strong>SIMULATED MODEL</strong> 模型内容来自演示提供方；测试命令结果仍以各自证据标签为准。</p>}</section>;
}

function ApprovalGate({ run, checkpoint, note, action, onNoteChange, onAction }: {
  run: RunRecord;
  checkpoint: ApprovalCheckpoint;
  note: string;
  action?: "approve" | "reject" | "retry";
  onNoteChange: (note: string) => void;
  onAction: (kind: "approve" | "reject") => void;
}) {
  const copy = APPROVAL_COPY[checkpoint];
  return <section className={`panel approval-gate-panel gate-${checkpoint}`} aria-labelledby="approval-gate-title">
    <div className="approval-gate-copy"><p className="eyebrow">{copy.eyebrow}</p><h2 id="approval-gate-title">{copy.title}</h2><p>{copy.description}</p>
      {checkpoint === "diff" && <code className="approval-binding">{run.patchArtifactId !== undefined ? `PATCH ARTIFACT #${run.patchArtifactId}` : "PATCH ARTIFACT"}{run.patchArtifactSha256 ? ` · ${run.patchArtifactSha256.slice(0, 16)}…` : " · 等待哈希摘要"}</code>}
    </div>
    <div className="approval-gate-controls">
      <label htmlFor="approval-note">审批意见 <span>可选</span></label>
      <textarea id="approval-note" rows={2} value={note} onChange={(event) => onNoteChange(event.target.value)} placeholder="记录批准依据，或说明拒绝原因。" />
      <div className="approval-gate-actions"><button className="button danger" disabled={!!action} onClick={() => onAction("reject")}>{action === "reject" ? "拒绝中…" : copy.reject}</button><button className="button primary" disabled={!!action || (checkpoint === "diff" && !run.patch)} onClick={() => onAction("approve")}>{action === "approve" ? "批准中…" : copy.approve}</button></div>
    </div>
  </section>;
}

function RunDetailPage({ id, onUpdated }: { id: string; onUpdated: (run: RunRecord) => void }) {
  const [run, setRun] = useState<RunRecord>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string>();
  const [action, setAction] = useState<"approve" | "reject" | "retry">();
  const [actionError, setActionError] = useState<string>();
  const [refreshedAt, setRefreshedAt] = useState<Date>();
  const [approvalNote, setApprovalNote] = useState("");
  const [liveUpdateMode, setLiveUpdateMode] = useState<LiveUpdateMode>("connecting");
  const [streamAttempt, setStreamAttempt] = useState(0);
  const latestEventSequence = useRef(0);
  const requestSequence = useRef(0);
  const appliedRequestSequence = useRef(0);
  const streamRetries = useRef(0);
  const eventSource = useRef<EventSource | null>(null);
  const checkpoint = run ? approvalCheckpointFor(run) : undefined;
  const workerActive = !!run?.execution && ACTIVE_EXECUTION_STATES.has(run.execution.state);
  const runIsTerminal = !!run && TERMINAL_STATUSES.has(run.status);
  const basePollInterval = run?.status === "awaiting_approval" ? 10_000 : run && (ACTIVE_STATUSES.has(run.status) || workerActive) ? 1_500 : undefined;
  const pollInterval = liveUpdateMode === "live" && run?.status !== "awaiting_approval" ? undefined : basePollInterval;

  const applyRun = useCallback((next: RunRecord) => {
    latestEventSequence.current = Math.max(latestEventSequence.current, ...next.events.map((event) => event.sequence), 0);
    if (TERMINAL_STATUSES.has(next.status)) {
      eventSource.current?.close();
      eventSource.current = null;
      setLiveUpdateMode("closed");
    }
    setRun(next);
    setError(undefined);
    setRefreshedAt(new Date());
    onUpdated(next);
  }, [onUpdated]);

  const load = useCallback(async (silent = false) => {
    const currentRequest = ++requestSequence.current;
    if (!silent) setLoading(true);
    try {
      const next = await getRun(id);
      if (currentRequest < appliedRequestSequence.current) return false;
      appliedRequestSequence.current = currentRequest;
      applyRun(next);
      return true;
    }
    catch (reason) {
      if (!silent) setError(reason instanceof Error ? reason.message : "获取运行详情失败。");
      return false;
    }
    finally { if (!silent) setLoading(false); }
  }, [applyRun, id]);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    if (!pollInterval) return;
    const timer = window.setInterval(() => void load(true), pollInterval);
    return () => window.clearInterval(timer);
  }, [load, pollInterval]);
  useEffect(() => {
    if (!run || runIsTerminal) {
      setLiveUpdateMode("closed");
      return;
    }

    const MAX_RECONNECTS = 4;
    let disposed = false;
    let streamFailed = false;
    let refreshTimer: number | undefined;
    let reconnectTimer: number | undefined;
    setLiveUpdateMode("connecting");

    const source = openRunEventStream(id, latestEventSequence.current);
    eventSource.current = source;
    const handleError = () => {
      if (disposed || streamFailed) return;
      streamFailed = true;
      source.close();
      setLiveUpdateMode("fallback");
      if (streamRetries.current >= MAX_RECONNECTS) return;
      const delay = Math.min(1_000 * 2 ** streamRetries.current, 8_000);
      streamRetries.current += 1;
      reconnectTimer = window.setTimeout(() => {
        if (!disposed) setStreamAttempt((attempt) => attempt + 1);
      }, delay);
    };
    const refreshFromEvent = (event: MessageEvent<string>) => {
      // Parse the event to reject malformed frames, but only advance the durable
      // cursor after a full RunDetail refresh succeeds. A failed refresh then
      // reconnects from the previous sequence and replays the event.
      if (getRunEventSequence(event) === undefined) return;
      if (refreshTimer !== undefined) window.clearTimeout(refreshTimer);
      refreshTimer = window.setTimeout(() => {
        void load(true).then((succeeded) => {
          if (!succeeded) handleError();
        });
      }, 180);
    };
    const handleOpen = () => {
      if (!disposed) {
        streamFailed = false;
        streamRetries.current = 0;
        setLiveUpdateMode("live");
      }
    };

    source.addEventListener("open", handleOpen);
    source.addEventListener("timeline", refreshFromEvent as EventListener);
    source.addEventListener("message", refreshFromEvent as EventListener);
    source.addEventListener("error", handleError);
    return () => {
      disposed = true;
      source.close();
      if (eventSource.current === source) eventSource.current = null;
      if (refreshTimer !== undefined) window.clearTimeout(refreshTimer);
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
    };
  }, [id, load, runIsTerminal, !!run, streamAttempt]);
  useEffect(() => { setApprovalNote(""); }, [checkpoint]);

  async function takeAction(kind: "approve" | "reject" | "retry") {
    if (!run) return;
    if (kind !== "retry" && !checkpoint) { setActionError("后端未返回可验证的审批节点，请刷新后重试。"); return; }
    setAction(kind); setActionError(undefined);
    try {
      // Invalidate any detail request that started before this mutation, so a
      // slow polling response cannot overwrite the action response.
      const actionBarrier = ++requestSequence.current;
      appliedRequestSequence.current = actionBarrier;
      const note = approvalNote.trim() || undefined;
      const next = kind === "approve" ? await approveRun(run.id, checkpoint!, note) : kind === "reject" ? await rejectRun(run.id, checkpoint!, note) : await retryRun(run.id, run.retryFrom);
      applyRun(next); setApprovalNote("");
    } catch (reason) { setActionError(reason instanceof Error ? reason.message : "操作失败。"); }
    finally { setAction(undefined); }
  }

  if (loading) return <div className="page"><StateView title="正在载入运行详情" tone="loading">正在从本地 API 获取状态和执行证据。</StateView></div>;
  if (error && !run) return <div className="page"><StateView title="无法载入运行" tone="error"><p>{error}</p><button className="button secondary" onClick={() => void load()}>重新加载</button></StateView></div>;
  if (!run) return null;
  const canApprove = run.status === "awaiting_approval" && checkpoint !== undefined;
  const canRetry = run.status === "failed";
  const showDiffGateEvidence = canApprove && checkpoint === "diff";
  return <div className="page run-page">
    <header className="run-header">
      <div className="run-title-block"><div className="run-identity"><code>RUN {run.id}</code><StatusBadge status={run.status} />{run.demoMode && <span className="demo-badge">SIMULATED MODEL</span>}</div><h1>{titleForRun(run)}</h1><p>{run.requirement || "后端未返回需求文本"}</p><div className="run-meta"><span>仓库 <strong>{run.repositoryName || run.repositoryId || "未提供"}</strong></span><span>创建于 <strong>{formatDate(run.createdAt)}</strong></span><span>当前节点 <strong>{run.currentStage || STATUS_LABEL[run.status]}</strong></span>{run.execution?.attemptId && <span>当前 Attempt <strong>{run.execution.attemptId}</strong></span>}</div></div>
      <div className="header-actions">
        <LiveUpdateIndicator mode={liveUpdateMode} />
        <WorkerIndicator execution={run.execution} />
        {canRetry && <button className="button secondary" disabled={!!action} onClick={() => void takeAction("retry")}>{action === "retry" ? "重试中…" : `从${run.retryFrom ? ` ${run.retryFrom} ` : "失败节点"}重试`}</button>}
        {TERMINAL_STATUSES.has(run.status) && !canRetry && <span className="terminal-label">运行已结束</span>}
      </div>
    </header>
    {actionError && <div className="inline-error" role="alert"><strong>操作未完成</strong><span>{actionError}</span></div>}
    {run.error && <div className="inline-error" role="alert"><strong>运行失败</strong><span>{run.error}</span></div>}
    {showDiffGateEvidence && <EvidenceView run={run} />}
    {canApprove && <ApprovalGate run={run} checkpoint={checkpoint} note={approvalNote} action={action} onNoteChange={setApprovalNote} onAction={(kind) => void takeAction(kind)} />}
    <Pipeline run={run} />
    <div className="detail-grid">
      <section className="panel agents-panel"><div className="panel-heading"><div><p className="eyebrow">AGENT RUNTIME</p><h2>Agent 状态</h2></div><span className="caption">{run.agents.filter((agent) => agent.state === "completed").length}/{run.agents.length} 完成</span></div><AgentCards agents={run.agents} /></section>
      <section className="panel plan-panel"><div className="panel-heading"><div><p className="eyebrow">EXECUTION PLAN</p><h2>任务计划</h2></div></div><PlanView plan={run.plan} runStatus={run.status} /></section>
    </div>
    <div className="detail-grid bottom-grid">
      <section className="panel timeline-panel"><div className="panel-heading"><div><p className="eyebrow">AUDIT TRAIL</p><h2>事件时间线</h2></div><button className="text-button" onClick={() => void load(true)}>立即刷新</button></div><Timeline run={run} refreshedAt={refreshedAt} /></section>
      <Stats run={run} />
    </div>
    {!showDiffGateEvidence && <EvidenceView run={run} />}
  </div>;
}

export default function App() {
  const [path, setPath] = useState(window.location.pathname);
  const [runs, setRuns] = useState<RunRecord[]>([]);
  const [runsError, setRunsError] = useState<string>();
  useEffect(() => { const listener = () => setPath(window.location.pathname); window.addEventListener("popstate", listener); return () => window.removeEventListener("popstate", listener); }, []);
  const refreshRuns = useCallback(async () => { try { setRuns((await listRuns()).items); setRunsError(undefined); } catch (reason) { setRunsError(reason instanceof Error ? reason.message : "运行列表加载失败"); } }, []);
  useEffect(() => { void refreshRuns(); }, [refreshRuns]);
  const updateRun = useCallback((next: RunRecord) => setRuns((current) => [next, ...current.filter((item) => item.id !== next.id)]), []);
  const runId = useMemo(() => {
    const matched = path.match(/^\/runs\/([^/]+)$/)?.[1];
    return matched === "new" ? undefined : matched;
  }, [path]);
  const page = runId ? <RunDetailPage key={runId} id={decodeURIComponent(runId)} onUpdated={updateRun} /> : <NewRunPage onCreated={(run) => { updateRun(run); navigate(`/runs/${run.id}`); }} />;
  return <AppShell runs={runs} runsError={runsError} refreshRuns={() => void refreshRuns()}>{page}</AppShell>;
}
