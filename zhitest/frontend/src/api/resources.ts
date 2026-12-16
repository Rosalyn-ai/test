import { http, unwrap } from "./client";
import type { AuditItem, DashboardSummary, Project, ProjectDraft, ProjectPage, User } from "./types";

export function login(username: string, password: string) {
  return unwrap<User>(http.post("/auth/login", { username, password }));
}

export function logout() {
  return unwrap<{ loggedOut: boolean }>(http.post("/auth/logout"));
}

export function currentUser() {
  return unwrap<User>(http.get("/auth/me"));
}

export function myAudit() {
  return unwrap<{ items: AuditItem[] }>(http.get("/auth/audit"));
}

export function listProjects(params: { q?: string; page: number; pageSize: number }) {
  return unwrap<ProjectPage>(http.get("/projects", { params }));
}

export function createProject(body: ProjectDraft) {
  return unwrap<Project>(http.post("/projects", body));
}

export function getProject(id: string) {
  return unwrap<Project>(http.get(`/projects/${id}`));
}

export function dashboardSummary() {
  return unwrap<DashboardSummary>(http.get("/dashboard/summary"));
}

export interface EndpointItem {
  id: string;
  disabled: boolean;
  method: string;
  path: string;
  summary: string;
  specVersion: number;
}

export interface GenerationTask {
  id: string;
  status: string;
  provider: string;
  model?: string | null;
  hasDetectionGuidance?: boolean;
  targetCount: number;
  draftCount?: number;
  caseGoalPerEndpoint?: number;
  underGoalCount?: number;
  succeededCount: number;
  failedCount: number;
  error: string | null;
}

export interface Assertion {
  type: string;
  header?: string;
  expected?: unknown;
  path?: string;
  minimum?: number;
  maximum?: number;
}

export interface CaseVersion {
  dependencies?: string[];
  pytestCode?: string | null;
  id: string;
  caseId: string;
  projectId: string | null;
  versionNumber: number;
  name: string;
  description: string;
  scenario: string;
  basis: string;
  method: string;
  relativePath: string;
  body: unknown;
  assertions: Assertion[];
  reviewStatus: string;
  origin: string;
  events: { id: string; action: string; reason: string | null; createdAt: string }[];
  history: { id: string; versionNumber: number; reviewStatus: string; name: string }[];
}

export interface RunItem {
  id: string;
  projectId: string;
  projectName: string | null;
  status: string;
  totalCount: number;
  executedCount: number;
  passedCount: number;
  assertionFailedCount: number;
  executionErrorCount: number;
  skippedCount: number;
  passRate: number | null;
  passRateText: string;
  abortReason: string | null;
  createdAt: string;
  finishedAt: string | null;
  results: {
    id: string;
    status: string;
    responseStatus: number | null;
    errorClass: string | null;
    errorMessage: string | null;
    request: { method?: string; url?: string; body?: unknown };
    // 列表接口不再返回响应体（体积优化），仅 GET /runs/{run_id} 明细返回。
    responseBody?: string | null;
    assertionResults: { type: string; header?: string; passed: boolean; message: string; errorClass: string | null; expected: unknown; actual: unknown }[];
  }[];
}

export interface ReportItem {
  id: string;
  runId: string;
  aiStatus: string;
  aiMessage: string;
  evidenceExpiresAt?: string | null;
  createdAt: string;
  data: {
    status: string;
    aiModel?: string | null;
    totalCount: number;
    executedCount: number;
    passedCount: number;
    assertionFailedCount: number;
    executionErrorCount: number;
    skippedCount: number;
    passRate: number | null;
    passRateText: string;
    coverage?: {
      status: string;
      message?: string;
      lineCoverage?: number | null;
      coveredLines?: number;
      totalLines?: number;
      files?: { path: string; lineCoverage: number | null; coveredLines: number; totalLines: number }[];
    } | null;
    snapshot: {
      baseUrl?: string;
      specVersions?: number[];
      siteScan?: SiteScanSummary;
      detectionGuidance?: { generationTaskId: string; guidance: string; caseVersionIds: string[] }[];
    };
    results: RunItem["results"];
  };
}

export interface SourceTargetTree {
  snapshotId?: string;
  warning?: string | null;
  targets: { id: string; path: string; qualifiedName: string; language: string; kind: string; line: number }[];
  parseErrors: { path: string; reason?: string; message?: string }[];
}

export function uploadSourceSnapshot(projectId: string, file: File) {
  return unwrap<{ snapshotId: string; fileCount: number; unpackedBytes: number }>(
    http.post(`/projects/${projectId}/source-snapshots`, file, { headers: { "Content-Type": "application/zip" } }),
  );
}

export function analyzeSourceSnapshot(projectId: string, snapshotId: string) {
  return unwrap<SourceTargetTree>(http.post(`/projects/${projectId}/target-tree`, { snapshotId }));
}

export function getSourceTargetTree(projectId: string) {
  return unwrap<SourceTargetTree>(http.get(`/projects/${projectId}/target-tree`));
}

export function generateSourceCase(projectId: string, targetId: string, args: unknown[], expected: unknown) {
  return unwrap<CaseVersion>(http.post(`/projects/${projectId}/source-cases`, { targetId, args, expected }));
}

export function runSourceCase(versionId: string) {
  return unwrap<{ id: string }>(http.post(`/source-cases/${versionId}/runs`));
}

export function loadDemoContract(projectId: string) {
  return unwrap<{ items: EndpointItem[] }>(http.post(`/projects/${projectId}/contract/demo`));
}

export function listEndpoints(projectId: string) {
  return unwrap<{ items: EndpointItem[] }>(http.get(`/projects/${projectId}/endpoints`));
}

export function createGeneration(projectId: string, detectionGuidance?: string) {
  return unwrap<GenerationTask>(http.post(`/projects/${projectId}/generation-tasks`, { detectionGuidance }));
}

export function getGeneration(taskId: string) {
  return unwrap<GenerationTask>(http.get(`/generation-tasks/${taskId}`));
}

export function listCases(projectId: string, reviewStatus?: string) {
  return unwrap<{ items: CaseVersion[] }>(http.get(`/projects/${projectId}/cases`, { params: { reviewStatus } }));
}

export function submitCase(versionId: string) {
  return unwrap<CaseVersion>(http.post(`/case-versions/${versionId}/submit`));
}

export function approveCase(versionId: string) {
  return unwrap<CaseVersion>(http.post(`/case-versions/${versionId}/approve`));
}

export function rejectCase(versionId: string, reason: string) {
  return unwrap<CaseVersion>(http.post(`/case-versions/${versionId}/reject`, { reason }));
}

export function editCase(versionId: string, body: { name?: string; description?: string; assertions?: Assertion[]; dependencies?: string[]; pytestCode?: string }) {
  return unwrap<CaseVersion>(http.post(`/case-versions/${versionId}/edit`, body));
}

/** US-07.1 补位：由接口用例的请求参数与断言生成 pytest 草稿并落库。 */
export function generatePytestDraft(versionId: string) {
  return unwrap<CaseVersion>(http.post(`/case-versions/${versionId}/pytest-draft`));
}

export interface PytestIssue {
  code: string;
  message: string;
  line?: number | null;
  column?: number | null;
  severity: string;
}

export interface PytestReport {
  valid: boolean;
  issueCount: number;
  errorCount: number;
  issues: PytestIssue[];
}

export interface BaselineDecision {
  allowed: boolean;
  decision: "pass" | "block";
  reason: string;
  codes: string[];
  report: PytestReport;
}

/** US-07.2：纯静态基线校验（免登录、不执行草稿代码），用于审核页实时提示。 */
export function validatePytest(code: string, declaredVariables: string[] = [], allowedNames: string[] = []) {
  return unwrap<PytestReport>(http.post("/pytest/validate", { code, declaredVariables, allowedNames }));
}

/** US-07.2：审核门禁决策，需登录，会写 pytest.baseline_check 审计留痕。 */
export function baselineGate(code: string, declaredVariables: string[] = [], allowedNames: string[] = []) {
  return unwrap<BaselineDecision>(http.post("/pytest/baseline-gate", { code, declaredVariables, allowedNames }));
}

export function createRun(projectId: string, confirmWrites: boolean) {
  return unwrap<RunItem>(http.post(`/projects/${projectId}/runs`, { confirmWrites }));
}

export function listRuns(projectId: string) {
  return unwrap<{ items: RunItem[] }>(http.get(`/projects/${projectId}/runs`));
}

export function getRun(runId: string) {
  return unwrap<RunItem>(http.get(`/runs/${runId}`));
}

export function cancelRun(runId: string) {
  return unwrap<RunItem>(http.post(`/runs/${runId}/cancel`));
}

export function getReport(runId: string) {
  return unwrap<ReportItem>(http.get(`/runs/${runId}/report`));
}

export function regenerateReportAnalysis(runId: string) {
  return unwrap<ReportItem>(http.post(`/runs/${runId}/report/analysis`, {}, { timeout: 45000 }));
}

export function listReports(projectId: string) {
  // 列表只返回索引字段，完整报告用 getReport(runId) 获取。
  return unwrap<{ items: Pick<ReportItem, "id" | "runId" | "aiStatus" | "createdAt">[] }>(
    http.get(`/projects/${projectId}/reports`),
  );
}

type OpenApiPreview = {
  endpoints: { method: string; path: string; summary: string }[];
  diff?: Record<"added" | "changed" | "missing", { method: string; path: string }[]> | null;
  errors: { loc: string; msg: string }[];
  warnings?: { loc: string; msg: string }[];
};

export function previewOpenApiUrl(projectId: string, url: string) {
  return unwrap<OpenApiPreview & { document: string }>(
    http.post(`/projects/${projectId}/openapi/preview-url`, { url }),
  );
}

export function previewOpenApi(projectId: string, document: string) {
  return unwrap<OpenApiPreview>(
    http.post(`/projects/${projectId}/openapi/preview`, { document }),
  );
}

export function confirmOpenApi(projectId: string, document: string) {
  return unwrap<{ saved: number; disabled: number }>(http.post(`/projects/${projectId}/openapi/confirm`, { document }));
}

export function checkTarget(projectId: string) {
  return unwrap<{ baseUrl: string; allowed: boolean }>(http.post(`/projects/${projectId}/target-check`));
}

export interface GithubCandidate {
  path: string;
  parseOk: boolean;
  endpointCount: number;
  error: string;
  openapi?: string;
}

export interface DetectionAnalysis {
  status: "succeeded" | "failed" | "not_configured";
  message: string;
  model?: string;
}

export interface GithubDetection {
  url: string;
  repo: { fullName: string; description: string; language: string; defaultBranch: string; htmlUrl: string };
  ref: string;
  fileCount: number;
  frameworks: string[];
  specCandidates: GithubCandidate[];
  analysis?: DetectionAnalysis;
}

export function detectGithubProject(projectId: string, url: string) {
  return unwrap<GithubDetection>(http.post(`/projects/${projectId}/github/detect`, { url }, { timeout: 120000 }));
}

export function importGithubSpec(projectId: string, url: string, specPath: string, autoGenerate: boolean, detectionGuidance?: string) {
  return unwrap<{ saved: number; disabled: number; generationTaskId?: string }>(
    http.post(`/projects/${projectId}/github/import`, { url, specPath, autoGenerate, detectionGuidance }),
  );
}

export interface SiteSecurityHeader {
  name: string;
  present: boolean;
}

export interface SiteProbeResult {
  path: string;
  status: number | null;
}

export interface SiteRedirect {
  from: string;
  to: string;
  status: number;
}

export interface SiteCandidate {
  path: string;
  status: number | null;
  parseOk: boolean;
  endpointCount: number;
  error: string;
  openapi?: string;
}

export interface SiteDetection {
  url: string;
  finalUrl: string;
  status: number;
  title: string;
  redirects: SiteRedirect[];
  technologies: string[];
  securityHeaders: SiteSecurityHeader[];
  probeResults: SiteProbeResult[];
  specCandidates: SiteCandidate[];
  analysis?: DetectionAnalysis;
}

export interface SiteScanSummary {
  url: string;
  finalUrl: string;
  status: number;
  title: string;
  technologies: string[];
  securityHeaders: SiteSecurityHeader[];
  probeResults: SiteProbeResult[];
  scannedAt: string;
}

export function detectSite(projectId: string, url: string) {
  return unwrap<SiteDetection>(http.post(`/projects/${projectId}/site/detect`, { url }, { timeout: 120000 }));
}

export function importSiteSpec(
  projectId: string, url: string, specPath: string, autoGenerate: boolean, updateBaseUrl: boolean, detectionGuidance?: string,
) {
  return unwrap<{ saved: number; disabled: number; generationTaskId?: string; scan: SiteScanSummary; baseUrlUpdated: boolean }>(
    http.post(`/projects/${projectId}/site/import`, { url, specPath, autoGenerate, updateBaseUrl, detectionGuidance }, { timeout: 60000 }),
  );
}

export function createDependencyDemo(projectId: string) {
  return unwrap<{ suiteId: string }>(http.post(`/projects/${projectId}/dependency-demo`));
}

export function listSuites(projectId: string) {
  return unwrap<{ items: { id: string; name: string; isRegression: boolean; caseIds: string[] }[] }>(
    http.get(`/projects/${projectId}/suites`),
  );
}

export function runSuite(suiteId: string, confirmWrites: boolean) {
  return unwrap<RunItem>(http.post(`/suites/${suiteId}/runs`, { confirmWrites }));
}

export interface EnvironmentItem {
  id: string;
  name: string;
  baseUrl: string;
  isActive: boolean;
}

export interface MemberItem {
  id: string;
  username: string;
  displayName: string;
  role: string;
}

export interface QuietHours {
  start: string;
  end: string;
}

export interface NotificationItem {
  kind: "completed" | "error" | "high" | null;
  projectId: string | null;
  targetId: string | null;
  eventCount: number;
  id: string;
  title: string;
  body: string;
  readAt: string | null;
  createdAt: string;
}

export interface DefectItem {
  id: string;
  projectId: string;
  runId: string | null;
  title: string;
  status: string;
  detail: Record<string, unknown>;
  createdAt: string;
  label: string;
}

export interface ScheduleItem {
  id: string;
  suiteId: string;
  suiteName: string;
  isRegression: boolean;
  cron: string;
  enabled: boolean;
  nextRunAt: string | null;
  createdAt: string;
}

export interface ScheduleEventItem {
  id: string;
  kind: string;
  message: string;
  runId: string | null;
  createdAt: string;
}

export function listEnvironments(projectId: string) {
  return unwrap<{ items: EnvironmentItem[] }>(http.get(`/projects/${projectId}/environments`));
}

export function createEnvironment(projectId: string, body: { name: string; baseUrl: string }) {
  return unwrap<EnvironmentItem>(http.post(`/projects/${projectId}/environments`, body));
}

export function activateEnvironment(projectId: string, environmentId: string) {
  return unwrap<{ active: string }>(http.post(`/projects/${projectId}/environments/${environmentId}/activate`));
}

export function deleteEnvironment(projectId: string, environmentId: string) {
  return unwrap<{ deleted: boolean }>(http.delete(`/projects/${projectId}/environments/${environmentId}`));
}

export function archiveProject(projectId: string) {
  return unwrap<{ id: string; status: string }>(http.post(`/projects/${projectId}/archive`));
}

export function restoreProject(projectId: string) {
  return unwrap<{ id: string; status: string }>(http.post(`/projects/${projectId}/restore`));
}

export function deleteProject(projectId: string) {
  return unwrap<{ deleted: boolean }>(http.post(`/projects/${projectId}/delete`, { confirm: true }));
}

export function listMembers(projectId: string) {
  return unwrap<{ owner: MemberItem & { userId: string }; items: MemberItem[] }>(http.get(`/projects/${projectId}/members`));
}

export function addMember(projectId: string, username: string, role: string) {
  return unwrap<{ id: string; role: string }>(http.post(`/projects/${projectId}/members`, { username, role }));
}

export function updateMemberRole(projectId: string, memberId: string, role: string) {
  return unwrap<{ id: string; role: string }>(http.post(`/projects/${projectId}/members/${memberId}/role`, { role }));
}

export function removeMember(projectId: string, memberId: string) {
  return unwrap<{ deleted: boolean }>(http.delete(`/projects/${projectId}/members/${memberId}`));
}

export function batchReview(projectId: string, action: "submit_and_approve" | "approve" | "reject", versionIds: string[], reason?: string) {
  return unwrap<{ count: number }>(http.post(`/projects/${projectId}/reviews/batch`, { action, versionIds, reason }));
}

export function listNotifications() {
  return unwrap<{ items: NotificationItem[]; unreadCount: number; quietHours: QuietHours | null }>(http.get("/notifications"));
}

export function saveQuietHours(hours: QuietHours | null) {
  return unwrap<{ quietHours: QuietHours | null }>(http.put("/notifications/quiet-hours", hours));
}

export function flagHighRisk(id: string) {
  return unwrap<DefectItem>(http.post(`/defects/${id}/high-risk`));
}

export function markNotificationRead(id: string) {
  return unwrap<NotificationItem>(http.post(`/notifications/${id}/read`));
}

export function markAllNotificationsRead() {
  return unwrap<{ count: number }>(http.post("/notifications/read-all"));
}

export function listDefects(projectId: string) {
  return unwrap<{ items: DefectItem[]; label: string }>(http.get(`/projects/${projectId}/defects`));
}

export function getDefect(id: string) {
  return unwrap<DefectItem>(http.get(`/defects/${id}`));
}

export function updateDefectStatus(id: string, status: string) {
  return unwrap<DefectItem>(http.post(`/defects/${id}/status`, { status }));
}

export function listSchedules(projectId: string) {
  return unwrap<{ items: ScheduleItem[]; note: string }>(http.get(`/projects/${projectId}/schedules`));
}

export function createSchedule(suiteId: string, cron: string) {
  return unwrap<{ id: string; cron: string; enabled: boolean; note: string }>(http.post(`/suites/${suiteId}/schedules`, { cron }));
}

export function updateSchedule(scheduleId: string, body: { cron?: string; enabled?: boolean }) {
  return unwrap<{ id: string; cron: string; enabled: boolean }>(http.post(`/schedules/${scheduleId}`, body));
}

export function listScheduleEvents(scheduleId: string) {
  return unwrap<{ items: ScheduleEventItem[] }>(http.get(`/schedules/${scheduleId}/events`));
}

export function createSuite(projectId: string, body: { name: string; caseIds: string[]; isRegression: boolean }) {
  return unwrap<{ id: string; name: string; isRegression: boolean }>(http.post(`/projects/${projectId}/suites`, body));
}

export async function downloadReport(runId: string, format: "html" | "json" | "pdf" | "png") {
  const response = await fetch(`/api/v1/runs/${runId}/report/export?format=${format}`, { credentials: "include" });
  if (!response.ok) {
    let message = "导出失败";
    try {
      const body = (await response.json()) as { message?: string };
      if (body.message) message = body.message;
    } catch {
      message = "导出失败";
    }
    throw new Error(message);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `zhitest-report-${runId.slice(0, 8)}.${format}`;
  link.click();
  URL.revokeObjectURL(url);
}

/** US-09.4 生成报告只读分享链接。 */
export function createReportShare(runId: string, ttlSeconds = 7 * 24 * 3600) {
  return unwrap<{ token: string; url: string; expiresAt: number; runId: string }>(
    http.post(`/runs/${runId}/report/share`, { ttlSeconds }),
  );
}

/** 系统配置：单个配置项。value 为生效值（密钥已脱敏）。 */
export interface SystemSettingItem {
  key: string;
  label: string;
  group: string;
  description: string;
  type: "str" | "int" | "bool";
  secret: boolean;
  requiresRestart: boolean;
  value: string | number | boolean;
  defaultValue: string | number | boolean;
  source: "environment" | "database";
  customized: boolean;
}

export interface ModelCallRecordItem {
  operationKey: string;
  attemptNo: number;
  model: string;
  promptVersion: string;
  strategy: string;
  inputVersion: string;
  durationMs: number;
  usage: Record<string, number>;
  result: string;
  failureReason: string | null;
  createdAt: string | null;
}

export interface ModelLimitAlertItem {
  level: "warning" | "exhausted";
  metric: string;
  message: string;
  thresholdPercent: number;
  currentValue: number;
  limitValue: number;
  createdAt: string | null;
}

/** US-10.2 管理员配置页的限额用量与阈值告警状态。 */
export interface ModelLimitsData {
  config: {
    maxCallsPerGeneration: number;
    callBudgetPerDay: number;
    tokenBudgetPerDay: number;
    alertThresholdPercent: number;
  };
  usage: {
    day: string;
    usedCalls: number;
    usedTokens: number;
    callPercent: number;
    tokenPercent: number;
    remainingCalls: number;
    remainingTokens: number;
  };
  level: "normal" | "warning" | "exhausted";
  alerts: ModelLimitAlertItem[];
  recentCalls: ModelCallRecordItem[];
}

/** 第 9 章模型配置状态：草稿、验证失败、可启用、已启用。密钥只回掩码。 */
export interface ModelConfigData {
  status: "草稿" | "验证失败" | "可启用" | "已启用";
  statuses: string[];
  reasons: string[];
  canEnable: boolean;
  enabled: boolean;
  values: { "llm.baseUrl": string; "llm.model": string; "llm.apiKey": string };
  updatedAt: string | null;
}

export interface SystemSettingsData {
  items: SystemSettingItem[];
  overview: {
    role: string;
    environment: string;
    appName: string;
    userCount: number;
    projectCount: number;
  };
  modelConfig: ModelConfigData;
  limits: ModelLimitsData;
}

/** 密钥项保持不变时回传该占位符，后端不会覆盖原值。 */
export const KEEP_SECRET = "__KEEP__";

export function getSystemSettings() {
  return unwrap<SystemSettingsData>(http.get("/settings"));
}

export function saveSystemSettings(changes: Record<string, string | number | boolean>) {
  return unwrap<SystemSettingsData>(http.put("/settings", { changes }));
}

export function resetSystemSettings() {
  return unwrap<SystemSettingsData>(http.post("/settings/reset"));
}

export function getModelLimits() {
  return unwrap<ModelLimitsData>(http.get("/settings/limits"));
}

/** AC-23：无效配置按未启用草稿保存，密钥用 KEEP_SECRET 表示不修改。 */
export function saveModelConfigDraft(changes: Record<string, string>) {
  return unwrap<{ modelConfig: ModelConfigData }>(http.post("/settings/model-config/draft", { changes }));
}

export function enableModelConfig() {
  return unwrap<{ modelConfig: ModelConfigData; items: SystemSettingItem[]; limits: ModelLimitsData }>(
    http.post("/settings/model-config/enable"),
  );
}

export function getSettingsAudit() {
  return unwrap<{ items: Array<{ action: string; keys: string[]; createdAt: string | null }> }>(
    http.get("/settings/audit"),
  );
}
