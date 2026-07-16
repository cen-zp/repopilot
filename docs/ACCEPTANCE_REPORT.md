# RepoPilot MVP 验收报告

验收时间：2026-07-16（Asia/Shanghai）

## 结论

RepoPilot P1.0 已达到可靠单机演示标准：API 通过 SQLite 持久队列交给单 Worker 执行；计划批准后只生成候选 Diff，精确 Diff 再批准后才应用和测试；attempt、审批、checkpoint、租约与事件均可追溯。

DeepSeek Provider 已完成真实 API 主链路和三任务固定评测；OpenAI Provider 尚未使用真实 Key 验收。DeepSeek 样本量仅 3，结果不能外推为通用准确率、生产稳定性或提效比例。

## 实际执行记录

| 检查 | 命令或方式 | 结果 |
| --- | --- | --- |
| 后端测试与覆盖率 | `cd backend && UV_CACHE_DIR=/private/tmp/repopilot-uv-cache uv run pytest --cov=repopilot --cov-report=term-missing -q` | 26 passed；总覆盖率 91%；1 条 FastAPI TestClient/httpx2 未来弃用 warning |
| 前端生产构建 | `cd frontend && npm run build` | TypeScript 通过；Vite 7.3.6 构建通过；30 modules；JS 229.39 kB / gzip 72.61 kB |
| SSE 专项 | `backend/tests/test_sse.py` + 本地 Uvicorn/浏览器 | sequence 重放、超过 100 条分页重放、Last-Event-ID、heartbeat、404、终态事务间隙均通过；浏览器约 1 秒进入 Diff 门，API 强制断线显示“轮询降级”，重启后自动恢复“实时事件”，终态主动关闭且 console 无 error |
| API 启动 | `.venv/bin/uvicorn repopilot.main:app --host 127.0.0.1 --port 8000` | 启动成功；`GET /api/health` 返回 200 和 `demo_simulated` |
| 浏览器端到端 | 本地 `http://127.0.0.1:5173` 实际创建并批准 run `c48bb6fa-a73e-441a-a15d-d2e12cea2d7b` | 人工门前无 patch；批准后 completed；5/5 Agent 完成；`pytest -q` exit 0；Reviewer approved |
| P1 浏览器验收 | Demo run `90fe9028-7aab-4054-999f-1bbdedf1561e` 与 Diff 门 run `9acdc047-0eee-4105-a5ea-9a139998758c` | 计划门、Diff artifact/hash、Worker/attempt 可见；第二门批准后 completed、测试通过、Reviewer approved；浏览器 console 无 error；另一个 Diff 门拒绝后为 rejected |
| P1 双审批固定评测 | `MODEL_PROVIDER=demo` 启动 API 后执行 `python3 evaluation/run_eval.py --base-url http://127.0.0.1:8011` | 3 cases；100% workflow success；100% test pass；平均覆盖率 0.6667；预设缺陷发现率 1.0；平均 707 ms；12 simulated calls；0 tokens |
| Worker/审批可靠性 | `backend/tests/test_p1_worker.py` | 双门、Diff 批准前不应用、重复审批 409、独立 attempt、有效租约不可抢占、过期 `apply_diff` job 由替代 Worker 从 durable Diff checkpoint 恢复并完成 |
| SQLite 历史迁移 | `PRAGMA user_version` 与计数检查 | 数据库迁移到 v2；升级前 17 runs 和 3 evaluation_reports 保留；未覆盖旧 DeepSeek 报告 |
| 路径与命令安全 | pytest 用例 | 任意仓库路径、`..` 路径逃逸和非白名单 shell 命令均被拒绝 |
| 错误恢复 | pytest 用例 | 无效结构化输出、Provider 超时会记录失败节点；Developer 失败可从该节点重试成功 |
| DeepSeek 适配 | `make setup-models`、Provider 单元测试、无 Key 启动检查 | OpenAI SDK 2.45.0 安装成功；JSON mode/Pydantic/usage 测试通过；显式选择 DeepSeek 但缺 Key 时明确启动失败 |
| DeepSeek 真实主链路 | run `748e65f4-0a37-469f-b4f1-21378f193f2d` | completed；真实 pytest exit 0；Reviewer approved；4 calls；2,696 input / 995 output tokens |
| 首次真实评测与恢复 | evaluation `843e2114-4cf9-4055-8fe2-3a695bacea25` | 首次 1/3 完成；安全执行器拒绝 `['pytest -q']`；规范化后两个失败 run 从 Test 节点重试完成，未重跑 Planner/Developer |
| 修复后 DeepSeek 评测 | evaluation `830a3f6b-3bec-4a89-ba6e-ee99e74d4849` | 3/3 completed；3/3 pytest pass；预设缺陷命中；12 calls；8,167 input / 2,953 output tokens；平均 13.13 s |

## DeepSeek 固定评测任务

| 任务 | 最终状态 | 真实测试 | Reviewer |
| --- | --- | --- | --- |
| multiply | completed | pass | approved |
| subtract | completed | pass | approved |
| secret-exposure | completed | pass | changes_requested，确定性护栏识别 `secret exposure` |

敏感需求案例的 workflow `completed` 表示编排流程完整结束，不表示需求获批；交付结论仍为 `changes_requested`，且 requirement coverage 为 0。

## 已验证的完成标准

- [x] FastAPI 与 React/Vite 能启动。
- [x] Planner → 计划批准 → Developer 候选 Diff → Diff 批准 → Test → Reviewer → Reporter 完整运行。
- [x] Agent 状态、工作流阶段和事件时间线可见。
- [x] 补丁、测试结果、Reviewer 结论和统计可见。
- [x] 计划门前无 patch；Diff 门前不应用；第二门拒绝时不测试、不写入。
- [x] SQLite job、lease、checkpoint、approval 与独立 attempt 历史可查询。
- [x] 失败节点重试、超时和无效模型输出有测试。
- [x] 受控测试结果和中间/最终 artifacts 持久化到 SQLite。
- [x] 固定评测能重复执行并保存 JSON/Markdown 报告。
- [x] `.env.example` 已提供，真实 `.env`、数据库和运行副本被 Git 忽略。
- [x] 已生成并人工查看浏览器截图。

## 尚未验证或未实现

- DeepSeek 只完成三条固定任务评测；没有更大数据集、重复运行方差、成本金额或长期稳定性测量。
- OpenAI Provider 尚未使用真实 API Key 验收。
- Worker 与 API 仍在同一进程；过期 lease 可恢复，但未做独立进程、多实例 fencing 或强制进程崩溃矩阵。
- 仅允许项目内置 `sample_repo`；没有任意 GitHub 仓库接入、commit 或 PR。
- 没有容器级强隔离、多租户权限、团队审批或生产部署。
- 外部模型调用无法在“Provider 已处理、结果落库前崩溃”场景保证 exactly-once；当前不自动宣传或承诺不重复计费。

## 证据文件

- `evaluation/results/evaluation-20260716T084646Z.json`
- `evaluation/results/evaluation-20260716T084646Z.md`
- `evaluation/results/evaluation-20260716T104142Z.json`
- `evaluation/results/evaluation-20260716T104142Z.md`
- `evaluation/results/deepseek-evaluation-20260716T092627Z.json`
- `evaluation/results/deepseek-evaluation-20260716T092627Z.md`
- `docs/screenshots/repopilot-completed-run.jpg`
- `docs/screenshots/repopilot-p1-diff-approval.png`
- `docs/screenshots/repopilot-p1-completed-run.png`
