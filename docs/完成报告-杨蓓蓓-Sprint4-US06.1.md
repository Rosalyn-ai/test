# 完成报告 — 杨蓓蓓 · Sprint 4 · US-06.1

## 任务

用户故事：**US-06.1 我希望上传的 ZIP 经校验后形成不可变快照**
任务：快照——路径校验 / 软链接 / 加密 / 解压缩与文件数限制 + 不可变校验
工作量 12 · P1 · 验收 AC-13

## 实现内容

### 1. 归档安全校验（上传前全量静态检查，失败不落盘任何文件）

| 校验项 | 规则 | 错误码 |
|---|---|---|
| 归档体积 | ≤ 20 MiB | ARCHIVE_TOO_LARGE / EMPTY_ARCHIVE |
| 条目数 | ≤ 500 | TOO_MANY_ENTRIES |
| 单文件解压大小 | ≤ 50 MiB | FILE_TOO_LARGE |
| 解压后总量 | ≤ 100 MiB | UNCOMPRESSED_TOO_LARGE |
| 压缩比 | ≤ 200（防 Zip Bomb） | SUSPICIOUS_RATIO |
| 路径穿越 | 拒绝 `../`、绝对路径、Windows 盘符、反斜杠、空字节、超长路径 | UNSAFE_PATH |
| 软链接 / 特殊文件 | 拒绝 symlink、重解析点、设备文件 | SYMLINK_ENTRY / SPECIAL_ENTRY |
| 加密条目 | 拒绝（无法安全审查内容） | ENCRYPTED_ENTRY |
| 格式 / 重复 | 非 ZIP 拒绝；重复路径拒绝 | INVALID_ARCHIVE / DUPLICATE_ENTRY |

### 2. 不可变快照

- 以 **SHA-256 内容寻址**：digest = 规范化「路径 + 内容 hash + 大小」清单的摘要
- 写入采用「临时目录解压 → 原子重命名（os.replace）」，失败不留半成品
- 目录以 digest 命名，落成后设为只读；相同内容重复上传直接复用，不重复落盘
- 数据库 `project_snapshots` 表记录 manifest、文件树、大小、摘要，附审计日志

### 3. API 与前端

- `POST /api/v1/projects/{id}/snapshots`：multipart 上传 ZIP → 生成快照（201）
- `GET  /api/v1/projects/{id}/snapshots`：快照列表
- `GET  /api/v1/projects/{id}/snapshots/{sid}`：详情（含 manifest）
- 项目详情页新增「代码快照（ZIP）」卡片：上传按钮、摘要展示、可展开文件清单

### 4. 新增文件 / 改动

新增：`models/snapshot.py`、`modules/snapshot/{__init__,security,store}.py`、`api/v1/snapshots.py`、`alembic/versions/0008_project_snapshots.py`
改动：`models/__init__.py`、`api/v1/router.py`、`pyproject.toml`（加 python-multipart）、前端 `resources.ts`、`ProjectDetailPage.tsx`

## 验证汇总

- 后端：应用导入、7 个新文件 AST 检查通过；迁移 `0008` 执行成功（表数 23 → 24）
- 前端：`tsc --noEmit` 通过；`npm run build` 通过
- 端到端（真实 API 实测，全部通过）：
  - 正常 ZIP → 201，文件数 2、字节数正确；文件真实落盘且内容一致
  - 重复上传 → 复用同一 digest（去重生效）
  - 列表 / 详情 → 200，manifest 完整
  - 攻击拦截：路径穿越、绝对路径、Windows 盘符、反斜杠穿越、软链接、加密条目、非 ZIP → 全部 422
  - 资源限制：501 个文件 → 413；单文件 51 MiB → 413
- 服务状态：API 8000 / 前端 5173 / 演示服务 8001 均正常

## 说明

- 存储根目录默认 `ZHITEST_SNAPSHOT_ROOT`（未设置时为后端工作目录下 `.runtime/snapshots`），可用环境变量覆盖。
- 本报告为 US-06.1 独立任务，与此前 US-05.2、US-09.4 无关；未改动他人功能代码。
- 本地为 SQLite 运行环境；迁移中默认值用 `CURRENT_TIMESTAMP`（PostgreSQL 同样支持），无方言专有语法。
