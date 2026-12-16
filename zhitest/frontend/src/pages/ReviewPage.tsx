import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Drawer, Form, Input, Modal, Select, Space, Table, Tabs, Tag, Typography } from "antd";
import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { ApiClientError, errorText } from "../api/client";
import { approveCase, baselineGate, batchReview, editCase, generatePytestDraft, listCases, rejectCase, runSourceCase, submitCase, validatePytest } from "../api/resources";
import type { Assertion, CaseVersion, PytestIssue } from "../api/resources";
import { useUiStore } from "../stores/ui";
import { REVIEW_LABEL } from "../utils/format";

const TABS = [
  { key: "draft", label: "草稿" },
  { key: "pending_review", label: "待审核" },
  { key: "confirmed", label: "已确认" },
  { key: "rejected", label: "已驳回" },
];

const HEADER_OPTIONS = [
  { value: "headerExists", label: "存在" },
  { value: "headerEquals", label: "等于" },
  { value: "headerContains", label: "包含" },
];

function isHeaderAssertion(assertion: Assertion) {
  return HEADER_OPTIONS.some(({ value }) => value === assertion.type);
}

interface GateFailure {
  message: string;
  codes: string[];
  issues: PytestIssue[];
}

/** 从 422 门禁拦截响应里取出结构化问题（后端 details: {decision, codes, issues, stage}）。 */
function gateFailureOf(error: unknown): GateFailure | null {
  if (!(error instanceof ApiClientError)) return null;
  const details = error.details as { codes?: unknown; issues?: unknown } | null;
  if (!details || typeof details !== "object" || !Array.isArray(details.issues)) return null;
  const issues = details.issues.filter(
    (item): item is PytestIssue => typeof item === "object" && item !== null && typeof (item as PytestIssue).code === "string",
  );
  return {
    message: error.message,
    codes: Array.isArray(details.codes) ? details.codes.map(String) : [],
    issues,
  };
}

function IssueList({ issues }: { issues: PytestIssue[] }) {
  return (
    <Space direction="vertical" size={4} style={{ width: "100%" }}>
      {issues.map((issue, index) => (
        <div key={`${issue.code}-${index}`}>
          <Tag color={issue.severity === "error" ? "red" : "orange"}>{issue.code}</Tag>
          {issue.line ? (
            <Typography.Text type="secondary">
              第 {issue.line} 行{issue.column ? `第 ${issue.column} 列` : ""}　
            </Typography.Text>
          ) : null}
          <Typography.Text>{issue.message}</Typography.Text>
        </div>
      ))}
    </Space>
  );
}

export function ReviewPage() {
  const projectId = useUiStore((state) => state.selectedProjectId);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [tab, setTab] = useState("draft");
  const [current, setCurrent] = useState<CaseVersion | null>(null);
  const [name, setName] = useState("");
  const [headerAssertions, setHeaderAssertions] = useState<Assertion[]>([]);
  const [dependencies, setDependencies] = useState<string[]>([]);
  const [pytestCode, setPytestCode] = useState("");
  const [liveCode, setLiveCode] = useState("");
  const [gateFailure, setGateFailure] = useState<GateFailure | null>(null);
  const [gateDecision, setGateDecision] = useState<{ allowed: boolean; codes: string[]; reason: string } | null>(null);
  const [gateRunning, setGateRunning] = useState(false);
  const [rejectOpen, setRejectOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [batchApproveOpen, setBatchApproveOpen] = useState(false);
  const [batchRejectOpen, setBatchRejectOpen] = useState(false);
  const [batchReason, setBatchReason] = useState("");

  useEffect(() => {
    setSelected([]);
    setBatchApproveOpen(false);
  }, [tab, projectId]);

  // 输入停顿 400ms 后再发起静态校验，避免每次按键都打接口。
  useEffect(() => {
    const timer = window.setTimeout(() => setLiveCode(pytestCode), 400);
    return () => window.clearTimeout(timer);
  }, [pytestCode]);

  const isPytest = current?.method === "PYTEST";
  const headersChanged = current !== null && JSON.stringify(headerAssertions) !==
    JSON.stringify(current.assertions.filter(isHeaderAssertion));
  // 源码用例天生是 pytest 用例；接口用例生成草稿后同样进入 pytest 代码编辑与门禁。
  const hasPytestDraft = Boolean(isPytest) || Boolean(pytestCode.trim());

  const query = useQuery({
    queryKey: ["cases", projectId, tab],
    queryFn: async () => (await listCases(projectId ?? "", tab)).data.items,
    enabled: Boolean(projectId),
  });

  const validation = useQuery({
    queryKey: ["pytest-validate", current?.id, liveCode],
    queryFn: async () => (await validatePytest(liveCode)).data,
    enabled: Boolean(current && hasPytestDraft),
    retry: false,
  });

  const gateIssues: PytestIssue[] = gateFailure
    ? gateFailure.issues
    : validation.data && !validation.data.valid
      ? validation.data.issues
      : [];
  const gateChecking = hasPytestDraft && (validation.isFetching || liveCode !== pytestCode);
  const gateBlocked = hasPytestDraft && (gateFailure !== null || (validation.data !== undefined && !validation.data.valid));

  const runGate = async () => {
    setGateRunning(true);
    try {
      const decision = (await baselineGate(pytestCode)).data;
      setGateDecision({ allowed: decision.allowed, codes: decision.codes, reason: decision.reason });
      setGateFailure(
        decision.allowed
          ? null
          : { message: decision.reason || "基线校验未通过", codes: decision.codes, issues: decision.report.issues },
      );
      setMessage(null);
    } catch (error) {
      setMessage(errorText(error));
    } finally {
      setGateRunning(false);
    }
  };
  const dependencyCases = useQuery({
    queryKey: ["cases", projectId, "dependency-options"],
    queryFn: async () => (await listCases(projectId ?? "")).data.items,
    enabled: Boolean(projectId && current),
  });

  const refresh = async () => {
    await queryClient.invalidateQueries({ queryKey: ["cases", projectId] });
    await queryClient.invalidateQueries({ queryKey: ["dashboard"] });
  };

  const act = useMutation({
    mutationFn: async (action: "submit" | "approve" | "reject" | "edit") => {
      if (!current) return;
      if (action === "submit") return submitCase(current.id);
      if (action === "approve") return approveCase(current.id);
      if (action === "reject") return rejectCase(current.id, reason);
      if (current.method === "PYTEST") return editCase(current.id, { name, pytestCode });
      // 接口用例生成过 pytest 草稿时，保存也要把草稿一起带回，否则修改会丢失。
      const body: Parameters<typeof editCase>[1] = { name, dependencies };
      if (headersChanged) {
        body.assertions = [...current.assertions.filter((item) => !isHeaderAssertion(item)), ...headerAssertions];
      }
      if (pytestCode.trim()) body.pytestCode = pytestCode;
      return editCase(current.id, body);
    },
    onSuccess: async (envelope) => {
      setMessage(null);
      setGateFailure(null);
      setGateDecision(null);
      if (envelope) {
        setCurrent(envelope.data);
        setHeaderAssertions(envelope.data.assertions.filter(isHeaderAssertion));
      }
      setRejectOpen(false);
      setReason("");
      await refresh();
    },
    onError: (error: unknown) => {
      setMessage(errorText(error));
      setGateFailure(gateFailureOf(error));
      setGateDecision(null);
    },
  });

  const draftGen = useMutation({
    mutationFn: async () => {
      if (!current) return null;
      return generatePytestDraft(current.id);
    },
    onSuccess: async (envelope) => {
      if (!envelope) return;
      setMessage(null);
      setGateFailure(null);
      setGateDecision(null);
      setCurrent(envelope.data);
      setPytestCode(envelope.data.pytestCode ?? "");
      setLiveCode(envelope.data.pytestCode ?? "");
      await refresh();
    },
    onError: (error: unknown) => setMessage(errorText(error)),
  });

  const batch = useMutation({
    mutationFn: (action: "submit_and_approve" | "approve" | "reject") =>
      batchReview(projectId ?? "", action, selected, batchReason),
    onSuccess: async (envelope) => {
      setMessage(null);
      setSelected([]);
      setBatchApproveOpen(false);
      setBatchRejectOpen(false);
      setBatchReason("");
      setCurrent(null);
      await refresh();
      setMessage(`已处理 ${envelope.data.count} 条`);
    },
    onError: (error: unknown) => setMessage(errorText(error)),
  });

  if (!projectId) {
    return (
      <Alert
        type="info"
        showIcon
        message="请先在顶部选择项目，或从项目详情进入。"
        action={<Button onClick={() => navigate("/projects")}>项目列表</Button>}
      />
    );
  }

  return (
    <div className="page-stack">
      <Typography.Title level={3} style={{ margin: 0 }}>
        测试用例审核
      </Typography.Title>
      <Alert type="info" showIcon message="生成结果先进入草稿。通过后才能执行。修改已确认内容会生成新版本并回到待审核。驳回必须填写原因。" />
      {query.isError ? <Alert type="error" showIcon message={errorText(query.error)} /> : null}
      {message && !rejectOpen && !batchRejectOpen && !batchApproveOpen ? <Alert type={message.startsWith("已处理") ? "success" : "error"} showIcon message={message} /> : null}
      <Tabs activeKey={tab} items={TABS} onChange={setTab} />
      {tab === "draft" || tab === "pending_review" ? (
        <Space>
          <Button type="primary" disabled={selected.length === 0} loading={batch.isPending} onClick={() => {
            if (tab === "draft") {
              setMessage(null);
              setBatchApproveOpen(true);
            } else {
              batch.mutate("approve");
            }
          }}>
            {tab === "draft" ? "批量审核通过" : "批量通过"}
          </Button>
          {tab === "pending_review" && (
            <Button danger disabled={selected.length === 0 || batch.isPending} onClick={() => setBatchRejectOpen(true)}>
              批量驳回
            </Button>
          )}
          <Typography.Text type="secondary">已选 {selected.length} 条</Typography.Text>
        </Space>
      ) : null}
      <Table
        rowKey="id"
        loading={query.isLoading}
        dataSource={query.data ?? []}
        locale={{ emptyText: "这一栏没有用例" }}
        rowSelection={
          tab === "draft" || tab === "pending_review"
            ? { selectedRowKeys: selected, onChange: (keys) => setSelected(keys.map(String)) }
            : undefined
        }
        pagination={{ pageSize: 8 }}
        onRow={(record) => ({
          onClick: () => {
            setCurrent(record);
            setName(record.name);
            setHeaderAssertions(record.assertions.filter(isHeaderAssertion));
            setDependencies(record.dependencies ?? []);
            setPytestCode(record.pytestCode ?? "");
            setLiveCode(record.pytestCode ?? "");
            setGateFailure(null);
            setGateDecision(null);
            setMessage(null);
          },
        })}
        columns={[
          { title: "用例", dataIndex: "name" },
          { title: "方法", dataIndex: "method", width: 90 },
          { title: "路径", dataIndex: "relativePath" },
          {
            title: "状态",
            dataIndex: "reviewStatus",
            width: 110,
            render: (value: string) => <Tag>{REVIEW_LABEL[value] ?? value}</Tag>,
          },
          { title: "版本", dataIndex: "versionNumber", width: 80 },
          { title: "断言数", width: 90, render: (_, row) => row.assertions.length },
        ]}
      />
      <Drawer
        title={current?.name}
        width={640}
        open={current !== null}
        onClose={() => setCurrent(null)}
      >
        {current ? (
          <Space direction="vertical" style={{ width: "100%" }} size="middle">
            {message ? <Alert type="error" showIcon message={message} /> : null}
            <div>来源：{current.origin === "mock" ? "MockGenerationProvider（不是真实模型）" : current.origin}</div>
            <div>场景：{current.scenario}</div>
            <Typography.Paragraph>{current.basis}</Typography.Paragraph>
            <Typography.Text type="secondary">
              {current.method} {current.relativePath}
            </Typography.Text>
            <pre className="json-preview">{JSON.stringify({ body: current.body, assertions: current.assertions }, null, 2)}</pre>
            <Form layout="vertical">
              <Form.Item label="用例名称">
                <Input value={name} onChange={(event) => setName(event.target.value)} />
              </Form.Item>
              {hasPytestDraft ? <Form.Item label="pytest 代码">
                <Input.TextArea rows={10} value={pytestCode} onChange={(event) => {
                  setPytestCode(event.target.value);
                  setGateFailure(null);
                  setGateDecision(null);
                }} />
              </Form.Item> : <Form.Item label="前置用例">
                <Select mode="multiple" value={dependencies} onChange={setDependencies}
                  optionFilterProp="label"
                  options={(dependencyCases.data ?? []).filter((item) => item.caseId !== current.caseId)
                    .map((item) => ({ value: item.caseId, label: item.name }))} />
              </Form.Item>}
              {!isPytest && <Form.Item label="响应头断言">
                <Space direction="vertical" style={{ width: "100%" }}>
                  {headerAssertions.map((assertion, index) => {
                    const update = (value: Assertion) => setHeaderAssertions((items) =>
                      items.map((item, i) => i === index ? value : item));
                    return (
                      <Space key={index} wrap>
                        <Input aria-label="响应头名称" placeholder="Content-Type" maxLength={128}
                          value={assertion.header ?? ""} onChange={(event) => update({ ...assertion, header: event.target.value })} />
                        <Select aria-label="响应头比较方式" style={{ width: 92 }} value={assertion.type}
                          options={HEADER_OPTIONS} onChange={(type) => update(
                            type === "headerExists" ? { type, header: assertion.header } : { ...assertion, type }
                          )} />
                        {assertion.type !== "headerExists" && <Input aria-label="响应头期望值" placeholder="application/pdf"
                          maxLength={1024} value={String(assertion.expected ?? "")}
                          onChange={(event) => update({ ...assertion, expected: event.target.value })} />}
                        <Button danger onClick={() => setHeaderAssertions((items) => items.filter((_, i) => i !== index))}>移除</Button>
                      </Space>
                    );
                  })}
                  <Button onClick={() => setHeaderAssertions((items) => [...items, { type: "headerExists", header: "" }])}>
                    添加响应头断言
                  </Button>
                  {headersChanged && <Typography.Text type="secondary">保存修改后即可提交审核。</Typography.Text>}
                </Space>
              </Form.Item>}
            </Form>
            {hasPytestDraft ? (
              <div
                data-testid="pytest-gate-panel"
                style={{
                  border: `1px solid ${gateBlocked ? "#ffa39e" : "#b7eb8f"}`,
                  borderRadius: 8,
                  padding: 12,
                  background: gateBlocked ? "#fff2f0" : "#f6ffed",
                }}
              >
                <Space align="center" wrap>
                  <Typography.Text strong>pytest 基线门禁（US-07.2）</Typography.Text>
                  {gateBlocked ? (
                    <Tag color="error">已拦截 · {gateIssues.length} 项问题</Tag>
                  ) : gateChecking ? (
                    <Tag>校验中…</Tag>
                  ) : validation.data?.valid ? (
                    <Tag color="success">校验通过</Tag>
                  ) : null}
                  <Button size="small" loading={gateRunning} onClick={runGate}>
                    运行门禁复核（写审计）
                  </Button>
                </Space>
                {gateDecision ? (
                  <Typography.Paragraph style={{ marginTop: 8, marginBottom: 0 }} type={gateDecision.allowed ? "success" : "danger"}>
                    门禁决策：{gateDecision.allowed ? "pass 放行" : `block 拦截（${gateDecision.codes.join(" / ")}）`}
                    {gateDecision.allowed ? "" : `　${gateDecision.reason}`}
                  </Typography.Paragraph>
                ) : null}
                {gateFailure ? (
                  <Typography.Paragraph style={{ marginTop: 8, marginBottom: 0 }} type="danger">
                    {gateFailure.message}
                  </Typography.Paragraph>
                ) : null}
                {gateIssues.length > 0 ? (
                  <div style={{ marginTop: 8 }}>
                    <IssueList issues={gateIssues} />
                  </div>
                ) : !gateChecking && validation.data?.valid ? (
                  <Typography.Paragraph style={{ marginTop: 8, marginBottom: 0 }} type="secondary">
                    语法、引用、模板变量与空断言均通过，可提交审核。
                  </Typography.Paragraph>
                ) : null}
              </div>
            ) : null}
            <Space wrap>
              {current.method === "PYTEST" && current.reviewStatus === "confirmed" && (
                <Button type="primary" onClick={async () => {
                  try {
                    await runSourceCase(current.id);
                    navigate("/runs");
                  } catch (error) { setMessage(errorText(error)); }
                }}>隔离执行 pytest</Button>
              )}
              {current.method !== "PYTEST" && (current.reviewStatus === "draft" || current.reviewStatus === "rejected") && (
                <Button onClick={() => draftGen.mutate()} loading={draftGen.isPending} disabled={headersChanged}>
                  生成 pytest 草稿
                </Button>
              )}
              <Button onClick={() => act.mutate("edit")} loading={act.isPending}>
                保存修改
              </Button>
              <Button onClick={() => act.mutate("submit")} disabled={headersChanged || gateBlocked || (current.reviewStatus !== "draft" && current.reviewStatus !== "rejected")} title={gateBlocked ? "基线校验未通过，需先修复 pytest 代码" : undefined}>
                提交审核
              </Button>
              <Button type="primary" onClick={() => act.mutate("approve")} disabled={headersChanged || gateBlocked || current.reviewStatus !== "pending_review"} title={gateBlocked ? "基线校验未通过，需先修复 pytest 代码" : undefined}>
                审核通过
              </Button>
              <Button danger onClick={() => setRejectOpen(true)} disabled={current.reviewStatus !== "pending_review"}>
                驳回
              </Button>
            </Space>
            <Typography.Title level={5}>版本</Typography.Title>
            {current.history.map((item) => (
              <div key={item.id}>
                v{item.versionNumber} {REVIEW_LABEL[item.reviewStatus] ?? item.reviewStatus} {item.name}
              </div>
            ))}
            <Typography.Title level={5}>审核记录</Typography.Title>
            {current.events.length === 0 ? <div>暂无</div> : null}
            {current.events.map((event) => (
              <div key={event.id}>
                {event.action} {event.reason ?? ""} {event.createdAt}
              </div>
            ))}
          </Space>
        ) : null}
      </Drawer>
      <Modal
        title="驳回原因"
        open={rejectOpen}
        onCancel={() => setRejectOpen(false)}
        onOk={() => act.mutate("reject")}
        okButtonProps={{ disabled: reason.trim().length === 0 }}
      >
        <Input.TextArea value={reason} onChange={(event) => setReason(event.target.value)} placeholder="必填" rows={4} />
        {message && rejectOpen ? <Alert style={{ marginTop: 12 }} type="error" message={message} /> : null}
      </Modal>
      <Modal
        title="批量审核通过"
        open={batchApproveOpen}
        onCancel={() => setBatchApproveOpen(false)}
        onOk={() => batch.mutate("submit_and_approve")}
        okText="确认通过"
        confirmLoading={batch.isPending}
        okButtonProps={{ disabled: selected.length === 0 || batch.isPending }}
      >
        <Typography.Paragraph>将提交并通过选中的 {selected.length} 条草稿。审核通过后，用例将进入「已确认」。</Typography.Paragraph>
        {message && batchApproveOpen ? <Alert type="error" showIcon message={message} /> : null}
      </Modal>
      <Modal
        title="批量驳回"
        open={batchRejectOpen}
        onCancel={() => setBatchRejectOpen(false)}
        onOk={() => batch.mutate("reject")}
        okButtonProps={{ disabled: batchReason.trim().length === 0, danger: true }}
        confirmLoading={batch.isPending}
      >
        <Input.TextArea value={batchReason} onChange={(event) => setBatchReason(event.target.value)} placeholder="驳回原因，必填" rows={4} />
      </Modal>
    </div>
  );
}
