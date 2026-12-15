# 完成进度报告 — 魏慧妍 · Sprint 4

- 分支：`feature/sprint4-wei-huiyan`（同步分支 `zhice_cac`；本次补全落在 `feature/sprint4-cac177`）
- 提交身份：CAC177 `<211296006+cac177@users.noreply.github.com>`；补全提交由 WorkBuddy 代提，未冒充原作者
- 生成时间：2026-12-01；补全更新：2026-12-07
- 范围：Sprint 4 中魏慧妍负责的两项任务

## 一、US-07.2 pytest 校验拦截（语法 / 引用 / 空断言）+ 审核流复用

任务原文：「我希望有问题的用例被拦截，修改后需重新审核」｜12 P1｜AC-15（原校验与审核流两条合并）

| 子项 | 状态 | 说明 |
| --- | --- | --- |
| 语法错误拦截 | 已完成 | `ast.parse` 捕获 SyntaxError，报告行号/列号/原因 |
| 错误引用拦截 | 已完成 | AST 遍历检测 Load 上下文未定义名；内置名/参数/赋值/import/函数类定义自动白名单 |
| 未声明模板变量拦截 | 已完成 | 检测字符串中的 `{{var}}`，未声明则拦截 |
| 空断言拦截 | 已完成 | 无 assert、`assert True`/`assert 1`/常量比较均判定为空断言 |
| 不静默丢弃 | 已完成 | 多个问题同时收集，结构化返回 `ValidationIssue` 列表 |
| 审核门禁（有问题被拦截） | 已完成 | `baseline_gate` 输出 pass/block 决策 + 问题编码；`evaluate_pytest_baseline` 写审计留痕 |
| 审核流复用接口 | 已完成 | `POST /api/v1/pytest/baseline-gate`（需登录）；`POST /api/v1/pytest/validate`（纯校验、免登录） |
| **门禁接入审核流（本次补全）** | **已完成** | `submit_review` / `approve_version` 携带 `pytestCode` 时强制跑 `_enforce_pytest_baseline`；block 返回 422 + 结构化 `codes`/`issues`/`stage`，用例状态不变。此前门禁只是独立端点，**无任何调用方**，文档里写的「调用方在 gate 返回 pass 后才继续」并未落地 |
| **拦截留痕保真（本次补全）** | **已完成** | `get_db` 在异常路径会 rollback，原先 block 时刚写入的 `pytest.baseline_check` 会被一并回滚；拦截前先提交一次，保证「有问题的用例为何被拦」可追溯 |
| **免登录端点修复（本次补全）** | **已完成** | 实测 `GET/POST /api/v1/pytest/validate` 返回 401，与代码注释及本报告「免登录」描述不符；根因是 `AuthGateMiddleware` 白名单只含 health/login，已补入该路径 |
| 修改后需重新审核 | 已验证 | 沿用既有 `edit_version` 状态机（confirmed 编辑后置 `pending_review`）；本次真机与集成测试验证：编辑产生 v2 → `pending_review` → 门禁对新版本仍生效，带问题草稿 approve 返回 422 |
| 单元测试 | 已完成 | `tests/test_pytest_validation.py` 17 项，全部通过 |
| **端到端集成测试（本次补全）** | **已完成** | `tests/test_pytest_baseline_e2e.py` 15 项，真实 Postgres + 登录态 + HTTP API，覆盖免登录校验、401 权限、放行/拦截决策、审计留痕、submit/approve 拦截、修改后重审 |
| **真机冒烟（本次补全）** | **已完成** | 对真实 uvicorn 进程发起请求，18/18 项通过（含 Worker 生成链路） |
| **全量回归（本次补全）** | **已完成** | 后端 `pytest -q` 94 项全部通过 |

**实现文件**：
- `zhitest/backend/app/modules/testing/pytest_validator.py`（校验器 + 门禁，纯标准库）
- `zhitest/backend/app/modules/testing/service.py`（`evaluate_pytest_baseline` 审计留痕；`_enforce_pytest_baseline` 强制关卡；submit/approve 接入）
- `zhitest/backend/app/api/v1/testing.py`（`ReviewBody` + 两个校验端点 + submit/approve 透传草稿）
- `zhitest/backend/app/core/middleware.py`（`pytest/validate` 加入免登录白名单）
- `zhitest/backend/tests/conftest.py`（`DATABASE_URL` 改为 `setdefault`，允许测试库地址由环境覆盖，消除硬编码环境）
- `zhitest/backend/tests/test_pytest_validation.py`（17 项静态单测）
- `zhitest/backend/tests/test_pytest_baseline_e2e.py`（15 项端到端集成测试）

## 二、技术使能：验收资产 — 固定验收资产准备

任务原文（Sprint 表）：「API 样例、Python 样例、故障样例、权限样例」｜10 P1｜需求 §12.3

| 类别 | 状态 | 文件 |
| --- | --- | --- |
| API 样例 | 已完成 | `test_assets/api/contract_v1.json`、`contract_v2.json` |
| Python 样例 | 已完成 | `test_assets/python/source.zip`（含 `src/discount.py` + 排除项 `.env`/`.venv`） |
| 故障样例 | 已完成 | `test_assets/fault/`：坏引用、不支持结构、Swagger2、缺失接口、路径穿越 ZIP、软链接 ZIP |
| 验收样例 | 已完成 | `test_assets/README.md` 清单 + 根目录 `test_assets.py` 可执行验收入口 |
| 样例一致性 | 已校验 | 全部由 `test_assets.py` 原始常量导出；6 个 JSON 可解析、3 个 ZIP 结构正确 |

## 三、验证情况（如实标注）

### 2026-12-01 初版

- 已完成：17 项 pytest 单元测试通过；改动文件语法编译（`py_compile`）通过；JSON/ZIP 资产结构校验通过。
- 未能执行：完整集成测试（需 Postgres，`127.0.0.1:5432` 未开放，本机也无 Docker），API 端点运行时行为未做端到端验证。
- 结论：核心校验逻辑与门禁决策已验证；API 层与数据库交互部分留待具备 Postgres 的环境集成测试。

### 2026-12-07 首轮补全（门禁接入审核流 + 端到端验证）

环境：工作空间内嵌入式 PostgreSQL 16.2（`127.0.0.1:5432`），Alembic 迁移至 0006（23 张表）；FastAPI/uvicorn 8000、Worker、Vite 5173 均在本机运行。数据库文件、虚拟环境、依赖与日志全部位于 `E:/PBL/pbl5_7` 内。

| 验证项 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 静态单测 | `pytest tests/test_pytest_validation.py -q` | 17/17 通过 |
| US-07.2 单测 + 集成 | `pytest tests/test_pytest_validation.py tests/test_pytest_baseline_e2e.py -q` | 32/32 通过 |
| 后端全量回归 | `pytest -q` | **94/94 通过** |
| 真机端到端冒烟 | 对运行中的 uvicorn 发 HTTP 请求（登录、演示契约、Worker 生成、审核全链路） | **18/18 通过** |
| API 健康 | `GET /api/v1/health` | 200，`database: ok` |
| 前端 | `GET http://127.0.0.1:5173/` | 200 |

真机冒烟覆盖的关键断言：免登录 `validate` 对三类问题同时返回 `EMPTY_ASSERTION / UNDECLARED_VARIABLE / UNDEFINED_NAME`；`baseline-gate` 未登录 401、登录后 pass/block；`submit` 带问题草稿 422 且用例仍为 `draft`；`approve` 带问题草稿 422；修改已确认用例回到 `pending_review`（versionNumber=2）。

数据库迁移已实际执行（0001~0006），不再是「未涉及」。

### 2026-12-08 二次补全（草稿持久化，门禁改为硬关卡）

首轮的门禁依赖调用方在 `submit`/`approve` 时传 `pytestCode`，草稿不落库就无法保证「有问题的用例一定被拦截」——审核人跳过传参即可绕过。本次把草稿持久化到用例版本，门禁不再依赖调用方自觉。

| 改动 | 说明 |
| --- | --- |
| 模型 + 迁移 | `test_case_versions` 新增 `pytest_code`（Text，可空）与 `declared_variables`（JSON，默认 `[]`），迁移 `0006_pytest_draft`，已在开发库与测试库实际执行 |
| 草稿解析 | `_resolve_pytest_draft`：请求体优先，其次取版本上已持久化的草稿；两者都无才放行（存量 HTTP 用例） |
| 门禁回写 | `_apply_pytest_draft`：门禁放行后把本次校验的草稿写回版本，后续 `approve` 即使不传参也必然复检 |
| 修改继承 | `edit_version` 支持传入并替换 `pytestCode`；未传则继承，新版本回到 `pending_review` 仍受同一门禁约束 |
| 响应载荷 | `version_payload` 返回 `pytestCode` / `declaredVariables`，审核页可展示门禁依据 |
| 登录时序缺陷 | `get_db` 的 commit 在响应之后，登录刚建的会话未落库，客户端紧随的请求会偶发 401。`login` / `logout` 改为响应前显式提交 |

| 验证项 | 结果 |
| --- | --- |
| US-07.2 单测 + 端到端 | **35/35 通过**（新增 3 项：草稿落库后不传参被拦、edit 替换草稿、存量用例不误伤） |
| 后端全量回归 | **97/97 通过** |
| 真机端到端冒烟 | **23/23 通过**（新增：edit 替换草稿→落库可查→不传参 submit 被 422→换合法草稿放行） |

真机新增断言直接证明门禁不可绕过：`edit` 把草稿换成 `BAD_DRAFT` 后，`submit` **完全不传 body** 仍返回 422 且 `codes` 含 `EMPTY_ASSERTION`；换成合法草稿后不传参 `approve` 才放行。

## 四、事实说明（未夸大）

1. AC-15 为任务表原文关联编号；截图/描述中出现的 AC-16/AC-17 实际归属 US-08（隔离执行），不属于本任务范围，未声称覆盖。
2. 需求 §12.3 与 AC 定义原文不在仓库（见 `docs/missing-originals.md`），本报告依据任务表描述与现有代码整理，不声称"已按原文逐条验收通过"。
3. Sprint 表写「权限样例」，任务描述写「验收样例」，命名差异已在 `test_assets/README.md` 记录；权限/越权类断言保留在 `test_assets.py` 验收入口。
4. 上游 `duyiil/test` 的 revert 提交（PR #12）撤销了此前合入的 Sprint2 文档与 8 项修复；本次同步上游带入了该 revert，属团队既有决定，非本任务引入。
5. **门禁已于 2026-12-08 改为无条件强制**：草稿持久化在用例版本上（`pytest_code`），有草稿即校验；请求体传 `pytestCode` 只是可选的覆盖手段，不再是绕过路径。原「传入即强制、不传即放行」的遗留风险已消除。存量用例该列为 NULL，保持原审核行为，并已加回归测试防止误伤。
   新的对接约束：`US-07.1`（王雨飞）生成 pytest 草稿落库时应写入 `test_case_versions.pytest_code` 与 `declared_variables`，字段名已在 API 层固定为 `pytestCode` / `declaredVariables`，两边需对齐。
6. 本次修复的 401 缺陷是实测发现的（端到端测试先跑出 401，再定位到 `AuthGateMiddleware`），不是纸面推断。
7. 未做且不在本任务范围：安全渗透测试、真机性能压测、前端门禁结果展示 UI。这些需要单独排期与对应环境。
