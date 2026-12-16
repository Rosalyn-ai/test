import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Card, Collapse, Descriptions, List, Space, Tag, Typography } from "antd";
import { useEffect, useState } from "react";
import { DownloadOutlined, FilePdfOutlined, FileImageOutlined, LinkOutlined, CopyOutlined } from "@ant-design/icons";
import { useNavigate, useSearchParams } from "react-router-dom";
import { errorText } from "../api/client";
import { createReportShare, downloadReport, getReport, listReports, regenerateReportAnalysis } from "../api/resources";
import { useUiStore } from "../stores/ui";
import { RUN_LABEL, formatTime } from "../utils/format";

export function ReportPage() {
  const queryClient = useQueryClient();
  const analysis = useMutation({
    mutationFn: regenerateReportAnalysis,
    onSuccess: ({ data }) => queryClient.setQueryData(["report", data.runId], data),
  });
  const projectId = useUiStore((state) => state.selectedProjectId);
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const requested = params.get("run");
  const [runId, setRunId] = useState<string | null>(requested);
  useEffect(() => setRunId(requested), [requested]);
  const [exportError, setExportError] = useState<string | null>(null);
  const [shareUrl, setShareUrl] = useState<string | null>(null);
  const [shareNotice, setShareNotice] = useState<string | null>(null);

  const reports = useQuery({
    queryKey: ["reports", projectId],
    queryFn: async () => (await listReports(projectId ?? "")).data.items,
    enabled: Boolean(projectId),
  });
  const activeId = runId ?? reports.data?.[0]?.runId ?? null;
  const report = useQuery({
    queryKey: ["report", activeId],
    queryFn: async () => (await getReport(activeId ?? "")).data,
    enabled: Boolean(activeId),
    refetchInterval: ({ state }) => state.data?.aiStatus === "pending" ? 2000 : false,
  });

  if (!projectId) {
    return <Alert type="info" showIcon message="请先选择项目。" action={<Button onClick={() => navigate("/projects")}>项目列表</Button>} />;
  }

  const data = report.data?.data;
  const analysisPending = report.data?.aiStatus === "pending";
  const evidenceExpiresAt = report.data?.evidenceExpiresAt;
  const evidenceExpired = evidenceExpiresAt ? Date.parse(evidenceExpiresAt) <= Date.now() : false;
  return (
    <div className="page-stack">
      <Typography.Title level={3} style={{ margin: 0 }}>
        测试报告
      </Typography.Title>
      {reports.isError ? <Alert type="error" showIcon message={errorText(reports.error)} /> : null}
      {(reports.data ?? []).length === 0 && !reports.isLoading ? <Alert type="info" showIcon message="还没有数据报告。执行任务进入终态后才会生成。" /> : null}
      <Space wrap>
        {(reports.data ?? []).map((item) => (
          <Button key={item.id} type={item.runId === activeId ? "primary" : "default"} onClick={() => setRunId(item.runId)}>
            {item.runId.slice(0, 8)} · {formatTime(item.createdAt)}
          </Button>
        ))}
      </Space>
      {report.isError ? <Alert type="error" showIcon message={errorText(report.error)} /> : null}
      {exportError ? <Alert type="error" showIcon message={exportError} /> : null}
      {data && activeId ? (
        <>
          <Typography.Paragraph type="secondary" style={{ margin: "4px 0" }}>
            导出的报告可用于汇报留档：PDF / 图片适合直接插入材料，JSON / HTML 便于二次处理。
          </Typography.Paragraph>
          <Space wrap>
            <Button
              icon={<DownloadOutlined />}
              onClick={() => {
                setExportError(null);
                downloadReport(activeId, "json").catch((error: unknown) => setExportError(error instanceof Error ? error.message : "导出失败"));
              }}
            >
              下载 JSON
            </Button>
            <Button
              icon={<DownloadOutlined />}
              onClick={() => {
                setExportError(null);
                downloadReport(activeId, "html").catch((error: unknown) => setExportError(error instanceof Error ? error.message : "导出失败"));
              }}
            >
              下载 HTML
            </Button>
            <Button
              type="primary"
              icon={<FilePdfOutlined />}
              onClick={() => {
                setExportError(null);
                downloadReport(activeId, "pdf").catch((error: unknown) => setExportError(error instanceof Error ? error.message : "导出失败"));
              }}
            >
              导出 PDF
            </Button>
            <Button
              icon={<FileImageOutlined />}
              onClick={() => {
                setExportError(null);
                downloadReport(activeId, "png").catch((error: unknown) => setExportError(error instanceof Error ? error.message : "导出失败"));
              }}
            >
              导出图片
            </Button>
            <Button
              icon={<LinkOutlined />}
              onClick={() => {
                setShareNotice(null);
                createReportShare(activeId)
                  .then((envelope) => {
                    setShareUrl(`${window.location.origin}${envelope.data.url}`);
                    setShareNotice("只读链接已生成，7 天内有效，无需登录即可查看。");
                  })
                  .catch((error: unknown) => setShareNotice(error instanceof Error ? error.message : "生成失败"));
              }}
            >
              生成只读链接
            </Button>
            {evidenceExpiresAt && (evidenceExpired ? (
              <Tag>测试证据已到期</Tag>
            ) : (
              <Button icon={<DownloadOutlined />} href={`/api/v1/runs/${activeId}/evidence`}>
                下载测试证据
              </Button>
            ))}
          </Space>
          {shareUrl ? (
            <Alert
              type="success"
              showIcon
              style={{ marginTop: 8 }}
              message={shareNotice ?? "只读链接已生成"}
              description={
                <Space direction="vertical" style={{ width: "100%" }}>
                  <Typography.Text code copyable={{ text: shareUrl }}>
                    {shareUrl}
                  </Typography.Text>
                  <Button
                    size="small"
                    icon={<CopyOutlined />}
                    onClick={() => {
                      void navigator.clipboard.writeText(shareUrl);
                    }}
                  >
                    复制链接
                  </Button>
                </Space>
              }
            />
          ) : shareNotice ? (
            <Alert type="info" showIcon style={{ marginTop: 8 }} message={shareNotice} />
          ) : null}
          <Button disabled={analysisPending} loading={analysis.isPending} onClick={() => {
            setExportError(null);
            analysis.mutate(activeId, { onError: (error) => setExportError(errorText(error)) });
          }}>{report.data?.aiStatus === "failed" ? "重试模型研判" : "用大模型生成研判"}</Button>
          <Alert
            type={report.data?.aiStatus === "succeeded" ? "success" : analysisPending || report.data?.aiStatus === "mock" ? "info" : "warning"}
            showIcon
            message={analysisPending ? "正在生成模型研判" : data.aiModel ? `研判模型 ${data.aiModel}` : "测试研判"}
            description={<div style={{ whiteSpace: "pre-wrap" }}>{report.data?.aiMessage}</div>}
          />
          {data.snapshot.detectionGuidance?.length ? (
            <Collapse items={data.snapshot.detectionGuidance.map((group) => ({
              key: group.generationTaskId,
              label: `检测建议 · 生成任务 ${group.generationTaskId.slice(0, 8)} · ${group.caseVersionIds.length} 条关联用例`,
              children: <div style={{ whiteSpace: "pre-wrap" }}>{group.guidance}</div>,
            }))} />
          ) : null}
          <Card>
            <Descriptions column={{ xs: 1, md: 3 }}>
              <Descriptions.Item label="任务状态">{RUN_LABEL[data.status] ?? data.status}</Descriptions.Item>
              <Descriptions.Item label="断言通过率">{data.passRateText}</Descriptions.Item>
              <Descriptions.Item label="环境">{data.snapshot.baseUrl}</Descriptions.Item>
              <Descriptions.Item label="用例总数">{data.totalCount}</Descriptions.Item>
              <Descriptions.Item label="已执行">{data.executedCount}</Descriptions.Item>
              <Descriptions.Item label="通过">{data.passedCount}</Descriptions.Item>
              <Descriptions.Item label="断言失败">{data.assertionFailedCount}</Descriptions.Item>
              <Descriptions.Item label="执行错误">{data.executionErrorCount}</Descriptions.Item>
              <Descriptions.Item label="跳过">{data.skippedCount}</Descriptions.Item>
            </Descriptions>
          </Card>
          {data.snapshot.siteScan ? (
            <Card title="站点扫描">
              <Descriptions column={{ xs: 1, md: 3 }} size="small">
                <Descriptions.Item label="扫描地址">{data.snapshot.siteScan.url}</Descriptions.Item>
                <Descriptions.Item label="最终地址">{data.snapshot.siteScan.finalUrl}</Descriptions.Item>
                <Descriptions.Item label="HTTP 状态">{data.snapshot.siteScan.status}</Descriptions.Item>
                <Descriptions.Item label="页面标题">{data.snapshot.siteScan.title || "（无标题）"}</Descriptions.Item>
                <Descriptions.Item label="扫描时间">{formatTime(data.snapshot.siteScan.scannedAt)}</Descriptions.Item>
              </Descriptions>
              <Space wrap style={{ marginTop: 8 }}>
                {data.snapshot.siteScan.technologies.map((item) => (
                  <Tag key={item}>{item}</Tag>
                ))}
              </Space>
              <Space wrap style={{ marginTop: 8 }}>
                {data.snapshot.siteScan.securityHeaders.map((item) => (
                  <Tag key={item.name} color={item.present ? "green" : "red"}>
                    {item.name}：{item.present ? "已启用" : "缺失"}
                  </Tag>
                ))}
              </Space>
              <div style={{ marginTop: 8 }}>
                {data.snapshot.siteScan.probeResults.map((item) => `${item.path} → ${item.status ?? "连接失败"}`).join("；")}
              </div>
            </Card>
          ) : null}
          <Card title="行覆盖率" size="small">
            {data.coverage && (data.coverage.status === "collected" || data.coverage.status === "available") ? (
              <>
                <Typography.Text>
                  {data.coverage.lineCoverage == null ? "无可统计的代码行" : `${data.coverage.lineCoverage}%`}
                  {data.coverage.totalLines ? `（${data.coverage.coveredLines ?? 0} / ${data.coverage.totalLines} 行）` : ""}
                </Typography.Text>
                <List size="small" pagination={{ pageSize: 8 }} dataSource={data.coverage.files ?? []}
                  locale={{ emptyText: "暂无文件明细" }}
                  renderItem={(file) => <List.Item>{file.path} · {file.coveredLines}/{file.totalLines} 行</List.Item>} />
              </>
            ) : <Alert type="info" showIcon message={data.coverage?.message ?? "未采集行覆盖率"} />}
          </Card>
          <List
            header="原始结果"
            dataSource={data.results}
            renderItem={(item) => (
              <List.Item>
                <List.Item.Meta
                  title={`${item.request.method ?? ""} ${item.request.url ?? ""} · ${item.status} · HTTP ${item.responseStatus ?? "—"}`}
                  description={item.assertionResults.map((assertion) => {
                    if (!assertion.header) return assertion.message;
                    const actual = Array.isArray(assertion.actual) ? assertion.actual.join(" | ") : assertion.actual;
                    return `${assertion.message}，预期 ${assertion.expected ?? "存在"}，实际 ${actual ?? "未返回"}`;
                  }).join("；") || item.errorMessage}
                />
              </List.Item>
            )}
          />
        </>
      ) : null}
    </div>
  );
}
