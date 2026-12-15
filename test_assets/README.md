# 固定验收资产（Sprint 4 技术使能）

对应 Sprint 4 任务「技术使能：验收资产 — 固定验收资产准备」，需求依据 §12.3。
本目录把原先内嵌在根目录 `test_assets.py` 中的样例固化为独立文件，便于验收时复用、核对与版本管理。

## 资产清单

| 类别 | 文件 | 用途 |
| --- | --- | --- |
| API 样例 | `api/contract_v1.json` | 基准 OpenAPI 3.0.3 契约（`/auth/login`、`/items`、`/items/{itemId}`），含字段约束与示例 |
| API 样例 | `api/contract_v2.json` | 版本差异样例：新增必填 `stock`，用于重导入 / 版本管理 / 用例转待复核验收 |
| 故障样例 | `fault/contract_bad_refs.json` | 坏 `$ref` 与循环引用，验证"不静默丢弃"、错误可定位 |
| 故障样例 | `fault/contract_unsupported.json` | XML body / HEAD 等不支持结构，验证明确报错 |
| 故障样例 | `fault/swagger2.json` | Swagger 2.0 文档，验证兼容性 |
| 故障样例 | `fault/contract_missing_one.json` | 缺失一个接口，验证接口停用逻辑 |
| 故障样例 | `fault/path_traversal.zip` | ZIP 路径穿越（../evil.py），验证上传安全校验 |
| 故障样例 | `fault/symlink.zip` | 指向 /etc/passwd 的软链接，验证软链接拦截 |
| Python 样例 | `python/source.zip` | 源码 ZIP：`src/discount.py` 纯函数 + `.env` / `.venv` 排除项，用于静态 AST 分析（不执行用户代码） |
| 验收样例 | 根目录 `test_assets.py` | 上述样例的可执行验收入口；`TestAssetAcceptanceGaps` 逐字段锁定预留接口契约 |

## 与验收测试的对应

`test_assets.py` 中的模块级常量与本目录文件一一对应：

- `CONTRACT_V1` → `api/contract_v1.json`
- `CONTRACT_V2` → `api/contract_v2.json`
- `CONTRACT_WITH_BAD_REFS` → `fault/contract_bad_refs.json`
- `CONTRACT_WITH_UNSUPPORTED` → `fault/contract_unsupported.json`
- `SWAGGER_2_DOCUMENT` → `fault/swagger2.json`
- `CONTRACT_MISSING_ONE` → `fault/contract_missing_one.json`
- 恶意 ZIP（`../evil.py`、软链接）→ `fault/path_traversal.zip`、`fault/symlink.zip`
- `src/discount.py` 源码 ZIP → `python/source.zip`

样例均由 `test_assets.py` 的原始常量导出，保证与验收断言一致，避免手工抄写偏差。

## 事实说明（未夸大）

- 需求文档 V1.3 / §12.3 原文不在仓库（见 `docs/missing-originals.md`），因此本清单依据 Sprint 表任务描述与现有 `test_assets.py` 的验收断言整理，**不能声称已按 §12.3 原文逐条验收通过**。
- Sprint 追踪表原文写的是「API 样例、Python 样例、故障样例、**权限样例**」，而任务描述写「验收样例」。本目录以四类固定样例覆盖；权限/越权相关断言保留在 `test_assets.py` 的验收入口中，命名差异在此记录，待原文确认后统一。
- AC-16 / AC-17 的定义原文也不在仓库，仅能从用户故事关联语句间接对齐（AC-16：区分任务完成与测试通过；AC-17：隔离执行），故未在本资产中声称覆盖。
