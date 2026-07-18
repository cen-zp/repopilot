import { expect, test } from "@playwright/test";

async function createDemoRun(page: import("@playwright/test").Page, suffix: string) {
  await page.goto("/runs/new");
  await expect(page.getByLabel("目标仓库")).toHaveValue("sample_repo");
  await page.getByLabel("开发需求").fill(`Add a multiply(left, right) function and cover positive and negative inputs with pytest. E2E ${suffix}`);
  await page.getByLabel("验收标准").fill("multiply(3, 4) returns 12\npytest passes");
  await page.getByRole("button", { name: "启动工作流" }).click();
  await expect(page).toHaveURL(/\/runs\/[0-9a-f-]+$/);
}

test("repository selector loads the safe catalog and submits the selected id", async ({ page }) => {
  await page.route("**/api/repositories", (route) => route.fulfill({
    contentType: "application/json",
    body: JSON.stringify([
      { id: "sample_repo", backend: "copy", pinned_commit: null, capabilities: ["isolated_copy"] },
      { id: "admin_repo", backend: "git_worktree", pinned_commit: "b".repeat(40), capabilities: ["pinned_worktree", "container_test"] },
    ]),
  }));

  await page.goto("/runs/new");
  await expect(page.getByLabel("目标仓库")).toHaveValue("sample_repo");
  await page.getByLabel("目标仓库").selectOption("admin_repo");
  await expect(page.getByText(/锁定提交 b{12}/)).toBeVisible();
  await page.getByLabel("开发需求").fill("Verify repository selection payload.");

  const createRequest = page.waitForRequest((request) => request.url().endsWith("/api/runs") && request.method() === "POST");
  await page.getByRole("button", { name: "启动工作流" }).click();
  expect((await createRequest).postDataJSON()).toMatchObject({ repository: "admin_repo" });
});

test("double approval survives reload, advances by SSE, and closes at terminal state", async ({ page }) => {
  await createDemoRun(page, "double-approval");

  await expect(page.getByRole("heading", { name: "批准执行计划" })).toBeVisible();
  await expect(page.getByText("实时事件", { exact: true })).toBeVisible();

  await page.reload();
  await expect(page.getByRole("heading", { name: "批准执行计划" })).toBeVisible();
  await page.getByRole("button", { name: "批准计划并生成 Diff" }).click();

  await expect(page.getByRole("heading", { name: "批准精确 Diff" })).toBeVisible();
  await expect(page.getByText("待批准 Diff", { exact: true })).toBeVisible();
  await expect(page.locator(".approval-binding")).toContainText("PATCH ARTIFACT #");
  await page.getByRole("button", { name: "批准 Diff 并执行测试" }).click();

  await expect(page.locator(".run-identity .status-badge")).toContainText("已完成");
  await expect(page.getByText("运行已结束", { exact: true })).toBeVisible();
  await page.getByRole("tab", { name: /测试结果/ }).click();
  await expect(page.locator(".test-item .status-badge")).toContainText("通过");
  await expect(page.locator(".live-indicator")).toHaveCount(0);
});

test("SSE failure falls back to polling and reconnects", async ({ page }) => {
  const streamPattern = "**/api/runs/*/events/stream?**";
  const abortStream = async (route: import("@playwright/test").Route) => route.abort();
  await page.route(streamPattern, abortStream);

  await createDemoRun(page, "sse-fallback");
  await expect(page.getByText("轮询降级", { exact: true })).toBeVisible();

  await page.unroute(streamPattern, abortStream);
  await expect(page.getByText("实时事件", { exact: true })).toBeVisible({ timeout: 10_000 });
  await expect(page.getByRole("heading", { name: "批准执行计划" })).toBeVisible();
});
