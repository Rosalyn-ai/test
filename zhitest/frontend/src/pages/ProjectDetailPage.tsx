import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Card, Checkbox, Descriptions, Input, Space, Statistic, Tag, Typography, Upload } from "antd";
import { useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { errorText } from "../api/client";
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
  listSnapshots,
  loadDemoContract,
  previewOpenApi,
  previewOpenApiUrl,
  uploadSnapshot,
  type GithubDetection,
  type ProjectSnapshot,
  type SiteDetection,
} from "../api/resources";
import { useUiStore } from "../stores/ui";
import { RUN_LABEL, formatTime } from "../utils/format";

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
  const navigate = useNavigate();
  const setSelectedProjectId = useUiStore((state) => state.setSelectedProjectId);
  const queryClient = useQueryClient();
  const [taskId, setTaskId] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [openApiText, setOpenApiText] = useState("");
  const [openApiUrl, setOpenApiUrl] = useState("");
  const [openApiLoading, setOpenApiLoading] = useState(false);
  const [previewText, setPreviewText] = useState("");
  const [githubUrl, setGithubUrl] = useState("");
  const [githubResult, setGithubResult] = useState<GithubDetection | null>(null);
  const [githubBusy, setGithubBusy] = useState(false);
  const [siteUrl, setSiteUrl] = useState("");
  const [siteResult, setSiteResult] = useState<SiteDetection | null>(null);
  const [siteBusy, setSiteBusy] = useState(false);
  const [updateBaseUrl, setUpdateBaseUrl] = useState(true);
  const [snapshotError, setSnapshotError] = useState<string | null>(null);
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
      setActionError(null);
      await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
      await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
    },
    onError: (error: unknown) => setActionError(errorText(error)),
  });
  const generate = useMutation({
    mutationFn: () => createGeneration(projectId),
    onSuccess: (envelope) => {
      setActionError(null);
      setTaskId(envelope.data.id);
    },
    onError: (error: unknown) => setActionError(errorText(error)),
  });
  const snapshots = useQuery({
    queryKey: ["snapshots", projectId],
    queryFn: async () => (await listSnapshots(projectId)).data.items,
    enabled: projectId.length > 0,
  });
  const uploadSnap = useMutation({
    mutationFn: (file: File) => uploadSnapshot(projectId, file),
    onSuccess: async () => {
      setSnapshotError(null);
      await queryClient.invalidateQueries({ queryKey: ["snapshots", projectId] });
    },
    onError: (error: unknown) => setSnapshotError(errorText(error)),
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
  return (
    <div className="page-stack">
      <Space style={{ justifyContent: "space-between" }} wrap>
        <Typography.Title level={3} style={{ margin: 0 }}>
          {project.name}
        </Typography.Title>
        <Button onClick={() => navigate("/projects")}>返回列表</Button>
      </Space>
      {actionError ? <Alert type="error" showIcon message={actionError} /> : null}
      <Space wrap>
        <Button onClick={() => loadContract.mutate()} loading={loadContract.isPending}>
          载入演示契约
        </Button>
        <Button type="primary" onClick={() => generate.mutate()} loading={generate.isPending}>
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
              setPreviewText(`目标 ${result.data.baseUrl} 通过检查`);
            } catch (error) {
              setActionError(errorText(error));
            }
          }}
        >
          检查执行目标
        </Button>
      </Space>
      <Card title="代码快照（ZIP）">
        <Typography.Paragraph type="secondary" style={{ marginTop: 0 }}>
          上传源代码 ZIP，经安全校验（路径穿越 / 软链接 / 加密 / 压缩炸弹 / 数量与大小限制）后生成不可变快照，
          内容以 SHA-256 寻址，相同内容自动复用。
        </Typography.Paragraph>
        <Upload
          accept=".zip,application/zip"
          showUploadList={false}
          beforeUpload={(file) => {
            uploadSnap.mutate(file as File);
            return false;
          }}
        >
          <Button loading={uploadSnap.isPending}>上传 ZIP 生成快照</Button>
        </Upload>
        {snapshotError ? (
          <Alert type="error" showIcon message="快照失败" description={snapshotError} style={{ marginTop: 12 }} />
        ) : null}
        <div style={{ marginTop: 12 }}>
          {(snapshots.data ?? []).length === 0 ? (
            <Typography.Text type="secondary">暂无快照</Typography.Text>
          ) : (
            (snapshots.data ?? []).map((snap: ProjectSnapshot) => (
              <Card key={snap.id} size="small" style={{ marginBottom: 8 }} title={snap.originalName}>
                <Space direction="vertical" size={2} style={{ width: "100%" }}>
                  <Typography.Text code copyable style={{ fontSize: 12 }}>
                    {snap.digest}
                  </Typography.Text>
                  <Typography.Text type="secondary">
                    {snap.fileCount} 个文件 · {(snap.totalBytes / 1024).toFixed(1)} KiB · {formatTime(snap.createdAt)}
                  </Typography.Text>
                  <details>
                    <summary style={{ cursor: "pointer" }}>文件清单（{snap.tree.length}）</summary>
                    <div style={{ marginTop: 6, maxHeight: 180, overflow: "auto" }}>
                      {snap.tree.map((item) => (
                        <div key={item.path} style={{ fontSize: 12, fontFamily: "monospace" }}>
                          {item.path} <Typography.Text type="secondary">({item.size} B)</Typography.Text>
                        </div>
                      ))}
                    </div>
                  </details>
                </Space>
              </Card>
            ))
          )}
        </div>
      </Card>
      <Card title="OpenAPI 3.x / Swagger 2.0">
        <Space.Compact block style={{ marginBottom: 12 }}>
          <Input
            aria-label="OpenAPI 文件 URL"
            placeholder="https://example.com/openapi.yaml"
            value={openApiUrl}
            disabled={openApiLoading}
            onChange={(event) => setOpenApiUrl(event.target.value)}
          />
          <Button
            disabled={!openApiUrl.trim()}
            loading={openApiLoading}
            onClick={async () => {
              setOpenApiLoading(true);
              setOpenApiText("");
              setPreviewText("");
              setActionError(null);
              try {
                const { data } = await previewOpenApiUrl(projectId, openApiUrl.trim());
                setOpenApiText(data.document);
                setPreviewText(formatOpenApiPreview(data));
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
        <Input.TextArea rows={6} value={openApiText} onChange={(event) => setOpenApiText(event.target.value)} placeholder="粘贴 JSON 或 YAML" />
        <Space style={{ marginTop: 12 }}>
          <Button
            onClick={async () => {
              try {
                const result = await previewOpenApi(projectId, openApiText);
                setActionError(null);
                setPreviewText(formatOpenApiPreview(result.data));
              } catch (error) {
                setActionError(errorText(error));
              }
            }}
          >
            预览
          </Button>
          <Button
            type="primary"
            disabled={openApiLoading || !openApiText.trim()}
            onClick={async () => {
              try {
                const result = await confirmOpenApi(projectId, openApiText);
                setActionError(null);
                setPreviewText(`已保存 ${result.data.saved} 个接口`);
                await queryClient.invalidateQueries({ queryKey: ["endpoints", projectId] });
                await queryClient.invalidateQueries({ queryKey: ["project", projectId] });
              } catch (error) {
                setActionError(errorText(error));
              }
            }}
          >
            确认导入
          </Button>
          <input
            aria-label="上传 OpenAPI 文件"
            type="file"
            accept=".json,.yaml,.yml"
            onChange={async (event) => {
              const file = event.target.files?.[0];
              if (!file) return;
              setOpenApiText(await file.text());
            }}
          />
        </Space>
        {previewText ? <pre className="json-preview">{previewText}</pre> : null}
      </Card>
      <Card title="GitHub 项目接入">
        <Space wrap>
          <Input
            style={{ width: 380 }}
            value={githubUrl}
            onChange={(event) => setGithubUrl(event.target.value)}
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
                        onClick={async () => {
                          try {
                            const result = await importGithubSpec(projectId, githubUrl, candidate.path, false);
                            setActionError(null);
                            setPreviewText(`已导入 ${result.data.saved} 个接口`);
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
                        type="primary"
                        onClick={async () => {
                          try {
                            const result = await importGithubSpec(projectId, githubUrl, candidate.path, true);
                            setActionError(null);
                            setPreviewText(`已导入 ${result.data.saved} 个接口，用例生成任务已入队`);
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
            onChange={(event) => setSiteUrl(event.target.value)}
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
            检测网站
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
            {siteResult.specCandidates.filter((item) => item.parseOk).length === 0 ? (
              <Alert
                type="warning"
                showIcon
                message="没有探测到可解析的 OpenAPI/Swagger 接口定义。可以粘贴文档到上方 OpenAPI 区域，或换一个地址重试。"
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
                        onClick={async () => {
                          try {
                            const result = await importSiteSpec(projectId, siteUrl, candidate.path, false, updateBaseUrl);
                            setActionError(null);
                            const extra = result.data.baseUrlUpdated ? `；执行目标已更新为 ${result.data.scan.finalUrl}` : "";
                            setPreviewText(`已导入 ${result.data.saved} 个接口，站点扫描摘要已保存${extra}`);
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
                        type="primary"
                        onClick={async () => {
                          try {
                            const result = await importSiteSpec(projectId, siteUrl, candidate.path, true, updateBaseUrl);
                            setActionError(null);
                            const extra = result.data.baseUrlUpdated ? `；执行目标已更新为 ${result.data.scan.finalUrl}` : "";
                            setPreviewText(`已导入 ${result.data.saved} 个接口，用例生成任务已入队，站点扫描摘要已保存${extra}`);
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
          message={`生成任务 ${generation.data.status}（${generation.data.model ? `${generation.data.provider} / ${generation.data.model}` : generation.data.provider}）成功 ${generation.data.succeededCount} / 失败 ${generation.data.failedCount}`}
        />
      ) : null}
      <Card title="接口">
        {(endpoints.data ?? []).length === 0 ? "尚未载入契约" : null}
        {(endpoints.data ?? []).map((item) => (
          <div key={item.id}>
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
          <Statistic title="接口数" value={project.endpointCount} />
          <div className="stat-note">来自已保存的接口契约</div>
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
