# Sprint 5 站内通知与验收简报

**负责人** 王雨飞　　**执行** Codex 本地自动化　　**日期** 2026-12-15
**代码构建** [23e7dbd](https://github.com/duyiil/test/commit/23e7dbd46c39c775d22ffede4b49cdd406e9aebe)　　**数据版本** test_assets @ 56a7bf7、后端测试 @ 925070f，独立 PostgreSQL 16.2 测试库

## 交付与结果

- 最终构建选跑 71 项，全部通过。包含通知专项 3 项和安全专项 6 项。TypeScript 检查和 Vite 生产构建通过。数据库迁移已在临时库验证升级、回退和再升级。
- 合入主线新变更前，基于 7f3c76e 的开发版共执行 308 个不同用例，294 项通过，14 项为原有预期失败，涉及预留接口、资产导入与筛选等。两轮有重叠，分开统计。
- 按收件人、项目和事件类型合并 30 秒内的未读执行消息，展示次数并链接至最新报告。免打扰按北京时间设置，时段结束后显示合并提醒。高危由项目所有者在候选详情手工标记，立即写入其站内收件箱，跳过免打扰。页面仍按原有周期刷新。每次打开均复查归属。
- 部署时在后端运行 `alembic upgrade head` 至 `0014_notifications`，同步更新 API、Worker 和前端。本次未操作线上数据库。

## 逐项记录

依据《敏捷开发Sprint追踪表_第二组_V4》用户故事 A2:F45 和 Sprint5 迭代计划 A3:G14 暂时对应编号。仓库缺少正式 AC 定义，表中仅记录已核对的样例，不能据此宣布 26 项全部验收通过。未做浏览器人工走查。

| 编号 | 检查项 | 实际结果及缺口 | 证据 |
| --- | --- | --- | --- |
| AC-01 | 登录与项目归属 | 登录成功，跨项目访问被拒绝 | T71、T57 |
| AC-02 | 接口文档导入 | OpenAPI 预览和确认通过 | T58 |
| AC-03 | 接口变更 | 重导入仅重新审核受影响用例 | T59 |
| AC-04 | 用例审核 | 审核、修改、驳回和缺少断言拦截通过 | T16、T17 |
| AC-05 | 断言类型 | 缺失值区别于空值，字符串与数字不混用 | T60、T61 |
| AC-06 | 变量传递 | 从响应提取 ID 并代入下一步路径 | T10 |
| AC-07 | 依赖检查 | 缺少前置和循环依赖被拒绝，变量重名待补测 | T11、T12 |
| AC-08 | 写操作确认 | 未确认写入返回 409，环境禁写策略待核 | T20 |
| AC-09 | 提交幂等 | 同键重复提交返回同一任务，参数冲突被拒绝 | T62 |
| AC-10 | 读取超时 | 模拟超时，GET 共调用两次 | T13 |
| AC-11 | 写入超时与恢复 | 模拟 POST 超时只调用一次，恢复时不重放已完成用例 | T14、T63 |
| AC-12 | 任务取消 | 取消后可查看执行报告 | T20 |
| AC-13 | 源码快照 | 重复上传幂等，快照归属隔离。异常压缩包仍需复核 | T64 |
| AC-14 | 静态分析 | 解析目标时不运行用户模块 | T66 |
| AC-15 | pytest 生成及审核 | 生成草稿通过校验，错误草稿被拦截 | T67、T68 |
| AC-16 | 任务与用例结果 | 模拟接口的断言失败保留在报告中，真实源码失败样本待验 | T21、T22 |
| AC-17 | 容器隔离 | 本机未提供 Docker，未验证真实容器隔离，仅查阅运行配置 | 待验 |
| AC-18 | 行覆盖率 | 采集及故障时保留结果，校验零行与异常计数 | T42、T28 |
| AC-19 | 模型生成 | 模拟生成与中断恢复通过，未调用真实模型，计费限额待验 | T19 |
| AC-20 | 报告与导出 | 本地样例服务执行并检查 HTML、PDF、PNG 导出 | T23 |
| AC-21 | 模型分析降级 | 模拟分析成功及失败，原始执行明细保持一致 | T21、T22 |
| AC-22 | 统计口径 | 无可判定结果时不算通过，1 通过 3 失败时为 25% | T15 |
| AC-23 | 模型配置 | 密钥加密、掩码和审计脱敏通过，预算告警未核实 | T69、T08 |
| AC-24 | 归档与证据清理 | 归档删除及仅清理已过期证据通过 | T44、T70 |
| AC-25 | 站内通知 | 三类事件、30 秒分组、跨午夜免打扰、已读后失权再打开被拒绝 | T01、T02、T03 |
| AC-26 | 安全与网络策略 | 白名单、配置与审计脱敏、正常和受限重定向、DNS 校验共 6 项通过。并发压测和隔离环境另验 | T04、T09、T08、T06、T05、T07 |

## 最终构建测试索引

下列为两组 pytest 实测记录，均通过。用例位于 zhitest/backend/tests，编号对应上表。

| 证据 | 用例 | 秒 |
| --- | --- | ---: |
| T01 | `test_sprint5_notifications::test_completion_group_and_error` | 1.378 |
| T02 | `test_sprint5_notifications::test_quiet_hours_and_immediate_high_risk` | 0.999 |
| T03 | `test_sprint5_notifications::test_open_rechecks_project_ownership` | 1.145 |
| T04 | `test_site::test_parse_site_url_allows_public_literal_and_allowlisted` | 0.633 |
| T05 | `test_site::test_detect_site_blocks_redirect_to_private` | 0.682 |
| T06 | `test_site::test_detect_site_follows_redirects_and_records_chain` | 0.692 |
| T07 | `test_platform::test_ssrf_blocks_metadata_and_private_dns` | 0.635 |
| T08 | `test_settings::test_secret_never_appears_in_audit` | 0.895 |
| T09 | `test_settings::test_secret_is_masked_and_placeholder_keeps_value` | 0.935 |
| T10 | `test_sprint5_acceptance::test_variable_handoff` | 0.659 |
| T11 | `test_sprint5_acceptance::test_invalid_dependencies[deps0]` | 0.625 |
| T12 | `test_sprint5_acceptance::test_invalid_dependencies[deps1]` | 0.658 |
| T13 | `test_sprint5_acceptance::test_timeout_attempts[GET-2]` | 0.724 |
| T14 | `test_sprint5_acceptance::test_timeout_attempts[POST-1]` | 0.707 |
| T15 | `test_sprint5_acceptance::test_pass_rate_denominator` | 0.801 |
| T16 | `test_pipeline::test_generation_review_edit_and_reject` | 1.203 |
| T17 | `test_pipeline::test_empty_assertions_cannot_be_approved` | 0.985 |
| T18 | `test_pipeline::test_generation_keeps_other_targets_when_one_fails` | 0.970 |
| T19 | `test_pipeline::test_worker_resumes_interrupted_generation_without_duplicates` | 1.002 |
| T20 | `test_pipeline::test_write_confirmation_cancel_and_report` | 1.189 |
| T21 | `test_pipeline::test_auto_report_preserves_results_and_uses_run_guidance[succeeded]` | 1.079 |
| T22 | `test_pipeline::test_auto_report_preserves_results_and_uses_run_guidance[failed]` | 1.064 |
| T23 | `test_pipeline::test_worker_executes_against_author_sut_and_keeps_report` | 3.193 |
| T24 | `test_coverage::test_parse_coverage_json_normal` | 0.608 |
| T25 | `test_coverage::test_parse_coverage_json_without_totals_sums_files` | 0.647 |
| T26 | `test_coverage::test_parse_coverage_json_zero_statements_reports_none` | 0.682 |
| T27 | `test_coverage::test_collect_coverage_zero_lines_is_none` | 0.694 |
| T28 | `test_coverage::test_explicit_zero_in_totals_takes_precedence_over_file_counts` | 0.639 |
| T29 | `test_coverage::test_collect_rejects_invalid_line_counters[13-10]` | 0.675 |
| T30 | `test_coverage::test_collect_rejects_invalid_line_counters[-1-10]` | 0.648 |
| T31 | `test_coverage::test_collect_rejects_invalid_line_counters[1--1]` | 0.637 |
| T32 | `test_coverage::test_collect_rejects_invalid_line_counters[True-10]` | 0.744 |
| T33 | `test_coverage::test_collect_rejects_invalid_line_counters[1.5-10]` | 0.685 |
| T34 | `test_coverage::test_collect_rejects_invalid_line_counters[1-10]` | 0.669 |
| T35 | `test_coverage::test_parse_coverage_json_rejects_invalid_structure` | 0.652 |
| T36 | `test_coverage::test_collect_coverage_unavailable_when_unconfigured` | 0.676 |
| T37 | `test_coverage::test_collect_coverage_handles_http_error_response` | 0.617 |
| T38 | `test_coverage::test_collect_coverage_handles_broken_payload` | 0.646 |
| T39 | `test_coverage::test_collect_coverage_swallows_connect_error` | 0.646 |
| T40 | `test_coverage::test_collect_coverage_collected` | 0.664 |
| T41 | `test_coverage::test_execute_run_persists_collected_coverage` | 1.114 |
| T42 | `test_coverage::test_coverage_tool_failure_keeps_run_results` | 1.097 |
| T43 | `test_coverage::test_coverage_endpoint_defaults_to_unavailable` | 1.094 |
| T44 | `test_management::test_environments_archive_and_delete` | 1.032 |
| T45 | `test_management::test_members_add_role_and_remove` | 1.314 |
| T46 | `test_management::test_batch_review_approves_pending_cases` | 1.284 |
| T47 | `test_management::test_notification_read_and_defect_status` | 0.922 |
| T48 | `test_management::test_schedule_edit_disable_and_history` | 1.022 |
| T49 | `test_sharing::test_create_and_verify_roundtrip` | 0.670 |
| T50 | `test_sharing::test_verify_rejects_tampered_payload` | 0.603 |
| T51 | `test_sharing::test_verify_rejects_bad_signature` | 0.675 |
| T52 | `test_sharing::test_verify_rejects_malformed_and_expired` | 0.674 |
| T53 | `test_sharing::test_share_endpoint_requires_login` | 0.717 |
| T54 | `test_sharing::test_ttl_seconds_bounds_are_enforced` | 0.992 |
| T55 | `test_sharing::test_shared_report_rejects_invalid_token_without_leaking` | 0.706 |
| T56 | `test_sharing::test_share_token_payload_is_url_safe` | 0.653 |
| T57 | `test_projects::test_cross_project_access_is_not_found` | 1.544 |
| T58 | `test_platform::test_openapi_preview_and_confirm_generates_drafts` | 1.070 |
| T59 | `test_platform::test_openapi_reimport_only_reopens_affected_cases` | 1.153 |
| T60 | `test_assertions::test_missing_field_is_not_null` | 0.721 |
| T61 | `test_assertions::test_equals_does_not_coerce_string_and_number` | 0.721 |
| T62 | `test_platform::test_idempotent_resubmit_and_conflict` | 1.123 |
| T63 | `test_platform::test_stale_worker_does_not_replay_finished_case` | 1.118 |
| T64 | `test_platform::test_source_snapshot_upload_is_idempotent` | 1.319 |
| T65 | `test_platform::test_source_case_requires_review_and_writes_coverage_report` | 1.125 |
| T66 | `test_target_tree::test_analysis_never_executes_user_code` | 0.699 |
| T67 | `test_pytest_draft_generator::test_endpoint_generates_persists_and_passes_gate` | 1.011 |
| T68 | `test_pytest_draft_generator::test_edited_bad_draft_is_blocked_by_gate` | 1.087 |
| T69 | `test_settings::test_secret_encrypted_and_worker_can_read` | 0.907 |
| T70 | `test_artifacts::test_purge_expired_artifacts_removes_only_expired` | 1.124 |
| T71 | `test_auth::test_login_success_and_me` | 1.030 |
