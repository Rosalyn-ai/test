import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Card, Checkbox, Descriptions, Input, Space, Statistic, Tag, Typography } from "antd";
import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { errorText } from "../api/client";
import { SourceSnapshotCard } from "../components/SourceSnapshotCard";
import {
  checkTarget,
  confirmOpenApi,
  createGeneration,
  detectGithubProject,
  detectSite,
  getGeneration,
  getProject,
  importGithubSpec,
  importSiteSpec,
  listEndpoints,
  loadDemoContract,
  previewOpenApi,
  previewOpenApiUrl,
  type DetectionAnalysis,
  type GithubDetection,
  type SiteDetection,
} from "../api/resources";
import { useUiStore } from "../stores/ui";
import { RUN_LABEL, formatTime } from "../utils/format";

function DetectionAnalysisAlert({ analysis, onGenerate, generating }: {
  analysis?: DetectionAnalysis;
  onGenerate?: (guidance: string) => void;
  generating: boolean;
}) {
  if (!analysis) return null;
  const succeeded = analysis.status === "succeeded";
  return (
    <Alert
      type={succeeded ? "info" : "warning"}
      showIcon
      message={succeeded ? `模型研判 · ${analysis.model}` : "模型研判暂不可用"}
      description={<span style={{ whiteSpace: "pre-wrap" }}>{analysis.message}</span>}
      action={succeeded && onGenerate ? (
        <Button loading={generating} onClick={() => onGenerate(analysis.message)}>按检测建议生成草稿</Button>
      ) : undefined}
    />
  );
}

function formatOpenApiPreview(data: Awaited<ReturnType<typeof previewOpenApi>>["data"]) {
  const lines = data.endpoints.map(({ method, path }) => `${method} ${path}`);
  if (data.diff) {
    const { added, changed, missing } = data.diff;
    const groups = [
      { label: "新增", items: added },
      { label: "变化", items: changed },
      { label: "缺失（确认后停用）", items: missing },
    ];
    lines.push("", ...groups.flatMap(({ label, items }) => [
      `${label}（${items.length}）`,
      ...items.map(({ method, path }) => `  ${method} ${path}`),
    ]));
    if (!added.length && !changed.length && !missing.length) lines.push("契约无变化");
  }
  lines.push(...[...data.errors, ...(data.warnings ?? [])].map(({ loc, msg }) => `${loc}: ${msg}`));
  return lines.join("\n") || "没有接口";
}

export function ProjectDetailPage() {
  const { projectId = "" } = useParams();
  return <ProjectDetail key={projectId} projectId={projectId} />;
}

function ProjectDetail({ projectId }: { projectId: string }) {
  const navigate = useNavigate();
  const setSelectedProjectId = useUiStore((state) => state.setSelectedProjectId);
  const queryClient = useQueryClient();
  const [taskId, setTaskId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [openApiText, setOpenApiText] = useState("");
  const [openApiUrl, setOpenApiUrl] = useState("");
  const [openApiLoading, setOpenApiLoading] = useState(false);
  const [previewText, setPreviewText] = useState("");
  const [previewDocument, setPreviewDocument] = useState<string | null>(null);
  const [notice, setNotice] = useState("");

  function clearPreview() {
    setPreviewDocument(null);
    setPreviewText("");
    setNotice("");
    setActionError(null);
  }

  function showPreview(document: string, data: Awaited<ReturnType<typeof previewOpenApi>>["data"]) {
    setPreviewText(formatOpenApiPreview(data));
    setPreviewDocument(data.errors.length ? null : document);
  }

  function imported(result: { saved: number; disabled: number }, extra = "") {
    clearPreview();
    setNotice(`已保存 ${result.saved} 个接口，停用 ${result.disabled} 个接口${extra}`);
    void queryClient.invalidateQueries({ queryKey: ["projects"] });
    void queryClient.invalidateQueries({ queryKey: ["cases", projectId] });
  }

  const [githubUrl, setGithubUrl] = useState("");
  const [githubResult, setGithubResult] = useState<GithubDetection | null>(null);
  const [githubBusy, setGithubBusy] = useState(false);
  const [siteUrl, setSiteUrl] = useState("");
  const [siteResult, setSiteResult] = useState<SiteDetection | null>(null);
  const [siteBusy, setSiteBusy] = useState(false);
  const [updateBaseUrl, setUpdateBaseUrl] = useState(true);
  const query = useQuery({
    queryKey: ["project", projectId],
    queryFn: async () => (await getProject(projectId)).data,
    enabled: projectId.length > 0,
    retry: false,
  });
  const endpoints = useQuery({
    queryKey: ["endpoints", projectId],
    queryFn: async () => (await listEndpoints(projectId)).data.items,
    enabled: projectId.length > 0,
  });
  const generation = useQuery({
    queryKey: ["generation", taskId],
    queryFn: async () => (await getGeneration(taskId ?? "")).data,
    enabled: Boolean(taskId),
    refetchInterval: (current) => {
      const status = current.state.data?.status;
      return status === "queued" || status === "running" ? 2000 : false;
    },
  });
  const loadContract = useMutation({
    mutationFn: () => loadDemoContract(projectId),
    onSuccess: async () => {
      clearPreview();
      await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
      await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
    },
    onError: (error: unknown) => setActionError(errorText(error)),
  });
  const generate = useMutation({
    mutationFn: (guidance?: string) => createGeneration(projectId, guidance),
    onSuccess: (envelope) => {
      setActionError(null);
      setTaskId(envelope.data.id);
    },
    onError: (error: unknown) => setActionError(errorText(error)),
  });

  useEffect(() => {
    if (query.data) setSelectedProjectId(query.data.id);
  }, [query.data, setSelectedProjectId]);

  useEffect(() => {
    if (query.data?.baseUrl && !siteUrl) setSiteUrl(query.data.baseUrl);
  }, [query.data, siteUrl]);

  useEffect(() => {
    if (generation.data?.status === "succeeded" || generation.data?.status === "failed") {
      void queryClient.invalidateQueries({ queryKey: ["project", projectId] });
    }
  }, [generation.data?.status, projectId, queryClient]);

  if (query.isLoading) return <Card loading />;
  if (query.isError || !query.data) {
    return (
      <Alert
        type="error"
        showIcon
        message={errorText(query.error)}
        action={<Button onClick={() => navigate("/projects")}>返回列表</Button>}
      />
    );
  }
  const project = query.data;
  const archived = project.status === "archived";
  const busy = openApiLoading || loadContract.isPending;
  const canGenerate = !archived && project.endpointCount > 0;
  return (
    <div className="page-stack">
      <Space style={{ justifyContent: "space-between" }} wrap>
        <Typography.Title level={3} style={{ margin: 0 }}>
          {project.name}
        </Typography.Title>
        <Button onClick={() => navigate("/projects")}>返回列表</Button>
      </Space>
      {archived && <Alert type="warning" showIcon message="项目已归档，接口和用例仅供查看。如需修改，请先在环境与成员中恢复项目。" />}
      {notice && <Alert type="success" showIcon message={notice} />}
      {actionError ? <Alert type="error" showIcon message={actionError} /> : null}
      <Space wrap>
        <Button disabled={archived || busy} onClick={() => loadContract.mutate()} loading={loadContract.isPending}>
          载入演示契约
        </Button>
        <Button type="primary" disabled={!canGenerate || busy} onClick={() => generate.mutate(undefined)} loading={generate.isPending}>
          生成测试草稿
        </Button>
        <Button onClick={() => navigate("/reviews")}>去审核</Button>
        <Button onClick={() => navigate("/suites")}>用例集</Button>
        <Button onClick={() => navigate(`/projects/${projectId}/manage`)}>环境与成员</Button>
        <Button onClick={() => navigate("/defects")}>候选缺陷</Button>
        <Button onClick={() => navigate("/schedules")}>定时执行</Button>
        <Button
          onClick={async () => {
            try {
              const result = await checkTarget(projectId);
              setActionError(null);
              setNotice(`目标 ${result.data.baseUrl} 通过检查`);
            } catch (error) {
              setActionError(errorText(error));
            }
          }}
        >
          检查执行目标
        </Button>
      </Space>
      <Card title="OpenAPI 3.x / Swagger 2.0">
        <Space.Compact block style={{ marginBottom: 12 }}>
          <Input
            aria-label="OpenAPI 文件 URL"
            placeholder="https://example.com/openapi.yaml"
            value={openApiUrl}
            disabled={busy}
            onChange={(event) => {
              clearPreview();
              setOpenApiUrl(event.target.value);
            }}
          />
          <Button
            disabled={busy || !openApiUrl.trim()}
            onClick={async () => {
              clearPreview();
              setOpenApiLoading(true);
              setOpenApiText("");
              try {
                const { data } = await previewOpenApiUrl(projectId, openApiUrl.trim());
                setOpenApiText(data.document);
                showPreview(data.document, data);
              } catch (error) {
                setActionError(errorText(error));
              } finally {
                setOpenApiLoading(false);
              }
            }}
          >
            从 URL 读取并预览
          </Button>
        </Space.Compact>
        <Input.TextArea
          rows={6}
          value={openApiText}
          disabled={busy}
          onChange={(event) => {
            clearPreview();
            setOpenApiText(event.target.value);
          }}
          placeholder="粘贴 JSON 或 YAML"
        />
        <Space wrap style={{ marginTop: 12 }}>
          <Button
            disabled={busy || !openApiText.trim()}
            onClick={async () => {
              clearPreview();
              setOpenApiLoading(true);
              try {
                const { data } = await previewOpenApi(projectId, openApiText);
                showPreview(openApiText, data);
              } catch (error) {
                setActionError(errorText(error));
              } finally {
                setOpenApiLoading(false);
              }
            }}
          >
            预览
          </Button>
          <Button
            type="primary"
            disabled={archived || busy || previewDocument !== openApiText}
            onClick={async () => {
              if (previewDocument === null || previewDocument !== openApiText) return;
              setOpenApiLoading(true);
              try {
                const result = await confirmOpenApi(projectId, previewDocument);
                imported(result.data);
                await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
                await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
              } catch (error) {
                clearPreview();
                setActionError(errorText(error));
              } finally {
                setOpenApiLoading(false);
              }
            }}
          >
            确认导入
          </Button>
          <input
            aria-label="上传 OpenAPI 文件"
            type="file"
            accept=".json,.yaml,.yml"
            disabled={busy}
            onChange={async (event) => {
              const file = event.target.files?.[0];
              if (!file) return;
              event.target.value = "";
              clearPreview();
              setOpenApiText("");
              setOpenApiLoading(true);
              try {
                setOpenApiText(await file.text());
              } catch {
                setActionError("无法读取文件，请重新选择。");
              } finally {
                setOpenApiLoading(false);
              }
            }}
          />
          {openApiLoading && <Typography.Text>正在处理…</Typography.Text>}
        </Space>
        {!archived && openApiText.trim() && !previewText && !busy && (
          <div><Typography.Text type="secondary">请先预览当前内容，核对接口变化和停用项后再确认。</Typography.Text></div>
        )}
        {previewText ? <pre className="json-preview">{previewText}</pre> : null}
      </Card>
      <Card title="GitHub 项目接入">
        <Space wrap>
          <Input
            style={{ width: 380 }}
            value={githubUrl}
            disabled={githubBusy}
            onChange={(event) => {
              setGithubUrl(event.target.value);
              setGithubResult(null);
            }}
            placeholder="https://github.com/owner/repo"
          />
          <Button
            loading={githubBusy}
            onClick={async () => {
              try {
                setGithubBusy(true);
                const result = await detectGithubProject(projectId, githubUrl);
                setActionError(null);
                setGithubResult(result.data);
              } catch (error) {
                setGithubResult(null);
                setActionError(errorText(error));
              } finally {
                setGithubBusy(false);
              }
            }}
          >
            检测项目
          </Button>
        </Space>
        {githubResult ? (
          <div className="page-stack" style={{ marginTop: 12 }}>
            <Alert
              type="success"
              showIcon
              message={`${githubResult.repo.fullName}（${githubResult.repo.language || "未标注语言"}，分支 ${githubResult.ref}，约 ${githubResult.fileCount} 个文件）`}
              description={
                githubResult.repo.description
                  ? `${githubResult.repo.description}；框架指纹：${githubResult.frameworks.join("、")}`
                  : `框架指纹：${githubResult.frameworks.join("、")}`
              }
            />
            <DetectionAnalysisAlert
              analysis={githubResult.analysis}
              onGenerate={canGenerate ? (guidance) => generate.mutate(guidance) : undefined}
              generating={generate.isPending}
            />
            {githubResult.specCandidates.length === 0 ? (
              <Alert
                type="warning"
                showIcon
                message="没有找到 OpenAPI/Swagger 接口定义文件。可以粘贴文档到上方 OpenAPI 区域，或检查仓库中是否包含 openapi.json / swagger.yaml 等文件。"
              />
            ) : (
              githubResult.specCandidates.map((candidate) => (
                <Card key={candidate.path} size="small" title={candidate.path}>
                  {candidate.parseOk ? (
                    <Space wrap>
                      <span>
                        解析通过，{candidate.endpointCount} 个接口（OpenAPI {candidate.openapi ?? ""}）
                      </span>
                      <Button
                        disabled={archived || busy}
                        onClick={async () => {
                          try {
                            const result = await importGithubSpec(projectId, githubResult.url, candidate.path, false);
                            setActionError(null);
                            imported(result.data);
                            await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
                            await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
                          } catch (error) {
                            setActionError(errorText(error));
                          }
                        }}
                      >
                        导入接口
                      </Button>
                      <Button
                        disabled={archived || busy}
                        type="primary"
                        onClick={async () => {
                          try {
                            const guidance = githubResult.analysis?.status === "succeeded" ? githubResult.analysis.message : undefined;
                            const result = await importGithubSpec(projectId, githubResult.url, candidate.path, true, guidance);
                            setActionError(null);
                            imported(result.data, `，用例生成任务已入队`);
                            await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
                            await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
                            if (result.data.generationTaskId) setTaskId(result.data.generationTaskId);
                          } catch (error) {
                            setActionError(errorText(error));
                          }
                        }}
                      >
                        导入并生成用例
                      </Button>
                    </Space>
                  ) : (
                    <span>解析失败：{candidate.error || "未知原因"}</span>
                  )}
                </Card>
              ))
            )}
          </div>
        ) : null}
      </Card>
      <Card title="网站检测">
        <Space wrap>
          <Input
            style={{ width: 380 }}
            value={siteUrl}
            disabled={siteBusy}
            onChange={(event) => {
              setSiteUrl(event.target.value);
              setSiteResult(null);
            }}
            placeholder="https://example.com"
          />
          <Button
            loading={siteBusy}
            onClick={async () => {
              try {
                setSiteBusy(true);
                const result = await detectSite(projectId, siteUrl);
                setActionError(null);
                setSiteResult(result.data);
              } catch (error) {
                setSiteResult(null);
                setActionError(errorText(error));
              } finally {
                setSiteBusy(false);
              }
            }}
          >
            通过 URL 识别接口
          </Button>
        </Space>
        {siteResult ? (
          <div className="page-stack" style={{ marginTop: 12 }}>
            <Alert
              type="success"
              showIcon
              message={`${siteResult.title || "（无标题）"} · HTTP ${siteResult.status} · ${siteResult.finalUrl}`}
              description={
                siteResult.redirects.length > 0
                  ? `技术栈：${siteResult.technologies.join("、")}；重定向：${siteResult.redirects
                      .map((item) => `${item.from} → ${item.to}（${item.status}）`)
                      .join("；")}`
                  : `技术栈：${siteResult.technologies.join("、")}`
              }
            />
            <Card size="small" title="扫描结果">
              <Descriptions column={{ xs: 1, md: 2 }} size="small">
                <Descriptions.Item label="安全响应头">
                  <Space wrap>
                    {siteResult.securityHeaders.map((item) => (
                      <Tag key={item.name} color={item.present ? "green" : "red"}>
                        {item.name}：{item.present ? "已启用" : "缺失"}
                      </Tag>
                    ))}
                  </Space>
                </Descriptions.Item>
                <Descriptions.Item label="探测路径">
                  {siteResult.probeResults.map((item) => `${item.path} → ${item.status ?? "连接失败"}`).join("；")}
                </Descriptions.Item>
              </Descriptions>
            </Card>
            <DetectionAnalysisAlert
              analysis={siteResult.analysis}
              onGenerate={canGenerate ? (guidance) => generate.mutate(guidance) : undefined}
              generating={generate.isPending}
            />
            {siteResult.specCandidates.filter((item) => item.parseOk).length === 0 ? (
              <Alert
                type="warning"
                showIcon
                message="未发现可导入的 OpenAPI/Swagger 接口定义。可直接填写公开契约文件 URL 后重试。"
              />
            ) : (
              siteResult.specCandidates.map((candidate) => (
                <Card key={candidate.path} size="small" title={candidate.path}>
                  {candidate.parseOk ? (
                    <Space wrap>
                      <span>
                        解析通过，{candidate.endpointCount} 个接口（OpenAPI {candidate.openapi ?? ""}）
                      </span>
                      <Button
                        disabled={archived || busy}
                        onClick={async () => {
                          try {
                            const result = await importSiteSpec(projectId, siteResult.url, candidate.path, false, updateBaseUrl);
                            setActionError(null);
                            const extra = result.data.baseUrlUpdated ? `；执行目标已更新为 ${result.data.scan.finalUrl}` : "";
                            imported(result.data, `，站点扫描摘要已保存${extra}`);
                            await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
                            await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
                          } catch (error) {
                            setActionError(errorText(error));
                          }
                        }}
                      >
                        导入接口
                      </Button>
                      <Button
                        disabled={archived || busy}
                        type="primary"
                        onClick={async () => {
                          try {
                            const guidance = siteResult.analysis?.status === "succeeded" ? siteResult.analysis.message : undefined;
                            const result = await importSiteSpec(projectId, siteResult.url, candidate.path, true, updateBaseUrl, guidance);
                            setActionError(null);
                            const extra = result.data.baseUrlUpdated ? `；执行目标已更新为 ${result.data.scan.finalUrl}` : "";
                            imported(result.data, `，用例生成任务已入队，站点扫描摘要已保存${extra}`);
                            await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
                            await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
                            if (result.data.generationTaskId) setTaskId(result.data.generationTaskId);
                          } catch (error) {
                            setActionError(errorText(error));
                          }
                        }}
                      >
                        导入并生成用例
                      </Button>
                    </Space>
                  ) : (
                    <span>
                      {candidate.status !== null && candidate.status < 400 ? "解析失败：" : ""}
                      {candidate.error || `HTTP ${candidate.status ?? "连接失败"}`}
                    </span>
                  )}
                </Card>
              ))
            )}
            <Checkbox checked={updateBaseUrl} onChange={(event) => setUpdateBaseUrl(event.target.checked)}>
              导入后将项目执行目标更新为该站点（如有活动环境会一并停用）
            </Checkbox>
          </div>
        ) : null}
      </Card>
      {generation.data ? (
        <Alert
          type={generation.data.status === "failed" ? "error" : "info"}
          showIcon
          message={`生成任务 ${generation.data.status}（${generation.data.model ? `${generation.data.provider} / ${generation.data.model}` : generation.data.provider}）· 接口成功 ${generation.data.succeededCount} / 失败 ${generation.data.failedCount}`}
          description={[
            generation.data.draftCount !== undefined
              ? `已保存 ${generation.data.draftCount} 条草稿，每接口目标 ${generation.data.caseGoalPerEndpoint} 条。`
              : null,
            generation.data.underGoalCount
              ? `${generation.data.underGoalCount} 个接口生成数量低于目标，请核对契约描述和实际可测场景。`
              : null,
            generation.data.hasDetectionGuidance && generation.data.provider === "llm" ? "此任务已附带检测建议。" : null,
          ].filter(Boolean).join(" ")}
        />
      ) : null}
      <SourceSnapshotCard key={projectId} projectId={projectId} archived={archived} />
      <Card title="接口">
        {(endpoints.data ?? []).length === 0 ? "尚未载入契约" : null}
        {(endpoints.data ?? []).map((item) => (
          <div key={item.id}>
            {item.disabled && <Tag>已停用</Tag>}
            {item.method} {item.path} {item.summary}
          </div>
        ))}
      </Card>
      <Card>
        <Descriptions column={{ xs: 1, md: 2 }}>
          <Descriptions.Item label="环境标签">{project.envLabel}</Descriptions.Item>
          <Descriptions.Item label="Base URL">{project.baseUrl}</Descriptions.Item>
          <Descriptions.Item label="创建时间">{formatTime(project.createdAt)}</Descriptions.Item>
          <Descriptions.Item label="更新时间">{formatTime(project.updatedAt)}</Descriptions.Item>
          <Descriptions.Item label="描述" span={2}>
            {project.description || "无描述"}
          </Descriptions.Item>
        </Descriptions>
      </Card>
      <Space size="large" wrap>
        <Card>
          <Statistic title="启用接口数" value={project.endpointCount} />
          <div className="stat-note">已停用 {endpoints.data?.filter((item) => item.disabled).length ?? 0} 个接口</div>
        </Card>
        <Card>
          <Statistic title="用例数" value={project.caseCount} />
          <div className="stat-note">含草稿，不等于已确认</div>
        </Card>
        <Card>
          <Statistic
            title="最近执行"
            value={project.lastRun ? RUN_LABEL[project.lastRun.status] ?? project.lastRun.status : "暂无执行记录"}
          />
        </Card>
      </Space>
    </div>
  );
}
