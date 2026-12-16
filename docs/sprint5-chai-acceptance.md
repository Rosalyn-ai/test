# Sprint 5 柴诗雨验收记录

## AC-26 安全与网络策略

现有白名单继续用于本地和私网测试环境。出站连接使用通过校验的解析地址，并保留原始 HTTP Host 和 TLS SNI。网站检测、OpenAPI URL 导入、HTTP 执行和覆盖率采集共用这套连接逻辑。网站检测逐跳校验重定向，HTTP 执行对读请求校验后最多跟随一跳，写请求保留重定向响应。OpenAPI URL 导入和覆盖率采集使用最终资源地址。

保存新运行的证据时，已知敏感字段会被掩码，包括常见认证头、Cookie、查询参数和结构化 JSON 凭据字段。运行期断言和变量提取仍使用原始响应。本次验收覆盖约定字段和常见令牌格式。存量历史报告依靠原有保留策略管理。

| 样本 | 验收条件 | 自动化证据 |
| --- | --- | --- |
| 已校验的目标 | 连接使用已解析 IP，Host 和 SNI 保留逻辑主机名 | `test_outbound_connection_uses_validated_address_and_original_identity` |
| 重定向 | 目的地未获放行时没有第二次连接，写请求收到重定向后不重发 | `test_redirect_is_checked_before_contact_and_write_is_not_replayed` |
| 脱敏 | 保存副本掩码，原始运行数据供断言使用 | `test_evidence_masks_credentials_without_changing_live_outcome` |
| 读请求并发 | 固定样本 5 条读请求同时进入处理，结果按输入顺序归集 | `test_read_concurrency_processes_five_in_parallel_and_preserves_order` |
| 超时降级 | 读请求超时重试一次，仍超时时保存执行错误 | `test_read_timeout_retries_once_and_keeps_timeout_result` |
| 隔离与清理 | 确认资源、只读和网络配置，模拟到期后清理容器 | `test_source_sandbox_applies_isolation_and_cleans_up_after_timeout` |
| 真实容器 | 正常 Python 样本可执行并生成覆盖率。进程为非 root，输入和根目录只读，只有回环接口 | `test_source_sandbox_runs_benign_fixture_with_non_root_and_readonly_input` |

真实容器样本依赖本地 `zhitest-pytest:1` 镜像。确认 Docker 引擎运行后，在仓库根目录构建镜像。运行测试时使用独立的测试数据库。

```powershell
docker build -f zhitest/backend/Dockerfile.pytest -t zhitest-pytest:1 zhitest/backend
Set-Location zhitest/backend
$env:ZHITEST_TEST_DOCKER = '1'
.\.venv\Scripts\python.exe -m pytest tests/test_sprint5_acceptance.py -q
```

## AC-25 站内通知与免打扰测试

| 场景 | 操作和预期 | 验收状态 |
| --- | --- | --- |
| 执行完成 | 成功完成测试运行后刷新通知，执行者收到一条完成通知 | 已接入接口回归 |
| 用户隔离 | 登录另一账号，列表仅包含自己的通知。读取他人通知失败，全部已读不修改他人数据 | 已接入接口回归 |
| 跨项目鉴权 | 给无项目权限的测试账号提供另一项目的链接，进入项目仍由服务端拒绝 | 已用通知测试数据及项目详情接口覆盖 |
| 执行异常提醒 | 触发一条达到产品定义的异常运行。本人应收到对应类别提醒，仍能打开有权限的结果记录 | 待通知生产方接入异常事件 |
| 高危缺陷提醒 | 在验收项目产生符合产品定义的高危缺陷事件。具有访问权限的接收人收到高危提醒 | 待通知生产方接入高危事件 |
| 合并免打扰 | 在约定合并窗口内发送多条同类同项目事件，检查合并数量及未读计数。再发不同项目或不同类型事件，按契约分别呈现 | 待通知生产方提供合并键和窗口规则 |
| 打开通知时重新鉴权 | 有权限时收到可跳转通知，随后撤销项目权限，再打开原通知。目标详情仍应拒绝访问 | 目标服务端鉴权已回归，真实通知跳转及撤权需联调 |

完整的三类事件及免打扰由 Sprint 5 的通知开发任务提供。审核页门禁可视化测试在分工表中已标 Done。
