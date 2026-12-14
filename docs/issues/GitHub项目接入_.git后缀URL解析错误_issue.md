# [Bug] GitHub 项目接入：仓库 URL 以 `.git` 结尾时解析错误，接口返回 404

**建议标签**：`bug` `github-integration` `p2`
**关联模块**：`zhitest/backend/app/modules/github/service.py`
**发现日期**：2026-12-03
**分支**：`zhitest_match`

---

## 问题描述

GitHub 项目接入功能在用户输入从 GitHub 页面复制的标准 Clone URL（形如 `https://github.com/owner/repo.git`）时，项目检测失败，返回 `404 仓库不存在、已私有化或分支不存在`。实际仓库是公开且存在的。

根因是 URL 解析函数没有剥离仓库名末尾的 `.git` 后缀，导致该后缀被原样拼进 GitHub REST API 路径。

---

## 复现步骤

1. 启动后端与前端，使用 `admin` 登录。
2. 进入「项目接入 / GitHub 项目检测」入口。
3. 输入仓库地址：`https://github.com/duyiil/test.git`
4. 点击检测 / 创建项目。

**实际结果**：接口返回 `404 NOT_FOUND`，提示「仓库不存在、已私有化或分支不存在」。

**预期结果**：正常识别仓库 `duyiil/test`，返回仓库元数据并定位接口定义文件（本仓库无 OpenAPI 文件时应给出「未找到接口定义」的正常提示，而不是 404）。

---

## 根因定位

`zhitest/backend/app/modules/github/service.py:52-66`：

```python
_URL_RE = re.compile(
    r"^https?://(?P<host>[^/]+)/(?P<owner>[^/]+)/(?P<repo>[^/]+)"
    r"(?:/(?P<kind>tree|blob)/(?P<ref>[^/]+)(?P<path>/.*)?)?/?$"
)

def parse_github_url(url: str) -> dict[str, str]:
    ...
    return {
        "owner": match.group("owner"),
        "repo": match.group("repo"),   # <-- 此处未去掉 .git
        ...
    }
```

正则的 `(?P<repo>[^/]+)` 会把 `.git` 一起捕获。解析结果：

| 输入 | 当前 `repo` | 实际请求路径 | 结果 |
|---|---|---|---|
| `https://github.com/duyiil/test` | `test` | `/repos/duyiil/test` | 200 ✅ |
| `https://github.com/duyiil/test.git` | `test.git` | `/repos/duyiil/test.git` | 404 ❌ |

该 `repo` 会被 `repo_meta()`、`repo_tree()`、`fetch_file()` 三个函数直接使用，因此仓库元信息、目录树、文件内容获取全部受影响；带 `/tree/<ref>` 的路径同样触发。

---

## 修复建议

在 `parse_github_url()` 中剥离后缀：

```python
repo = match.group("repo").removesuffix(".git")
if not repo:
    raise AppError(422, "VALIDATION_ERROR", "仓库名无效")
```

注意点：

1. `str.removesuffix` 需要 Python 3.9+；若项目仍支持 3.8，改用 `repo[:-4] if repo.endswith(".git") else repo`。
2. 若需兼容 `.GIT`，用 `re.sub(r"\.git$", "", repo, flags=re.IGNORECASE)`。
3. 剥离应在 `owner` 校验之后、返回字典之前完成，保证后续三个 API 调用拿到统一干净的值。
4. 建议同步给 `parse_github_url()` 补单元测试。

---

## 建议补充的测试

| 用例 | 输入 | 期望 `repo` |
|---|---|---|
| 普通仓库 | `https://github.com/duyiil/test` | `test` |
| 带 `.git` | `https://github.com/duyiil/test.git` | `test` |
| 带 `.git` + 末尾斜杠 | `https://github.com/duyiil/test.git/` | `test` |
| 带分支路径 | `https://github.com/duyiil/test.git/tree/main/docs` | `test`，`ref=main` |
| 非白名单主机 | `https://gitlab.com/duyiil/test.git` | 抛 422 |
| 仅 `.git` 仓库名 | `https://github.com/duyiil/.git` | 抛 422 |

---

## 临时规避方式

在修复发布前，粘贴仓库地址时手动删除结尾的 `.git`，例如使用 `https://github.com/duyiil/test`。

---

## 验收标准

- [ ] 输入 `https://github.com/duyiil/test.git` 不再返回 404，可正常进入接口定义检测流程。
- [ ] 带 `.git` 的 `/tree/<ref>` / `/blob/<ref>` 链接同样可解析。
- [ ] 上述 6 个单元测试用例全部通过。
- [ ] 非 github.com 主机仍被拒绝，SSRF 防护逻辑不受影响。
