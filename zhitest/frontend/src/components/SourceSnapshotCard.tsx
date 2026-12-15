import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Card, Input, List, Modal, Space, Typography } from "antd";
import { useState } from "react";
import { errorText } from "../api/client";
import { analyzeSourceSnapshot, generateSourceCase, getSourceTargetTree, uploadSourceSnapshot } from "../api/resources";

export function SourceSnapshotCard({ projectId, archived }: { projectId: string; archived: boolean }) {
  const [file, setFile] = useState<File | null>(null);
  const [targetId, setTargetId] = useState<string | null>(null);
  const [argsText, setArgsText] = useState("[]");
  const [expectedText, setExpectedText] = useState("");
  const queryClient = useQueryClient();
  const key = ["source-target-tree", projectId];
  const tree = useQuery({
    queryKey: key,
    queryFn: async () => (await getSourceTargetTree(projectId)).data,
    retry: false,
  });
  const upload = useMutation({
    mutationFn: async (archive: File) => {
      const { data } = await uploadSourceSnapshot(projectId, archive);
      return (await analyzeSourceSnapshot(projectId, data.snapshotId)).data;
    },
    onSuccess: (data) => queryClient.setQueryData(key, data),
  });
  const draft = useMutation({
    mutationFn: async (target: string) => {
      const args: unknown = JSON.parse(argsText);
      if (!Array.isArray(args)) throw new Error("位置参数必须是 JSON 数组");
      return (await generateSourceCase(projectId, target, args, JSON.parse(expectedText))).data;
    },
    onSuccess: () => {
      setTargetId(null);
      void queryClient.invalidateQueries({ queryKey: ["cases", projectId] });
    },
  });

  return (
    <Card title="源码快照与可测目标">
      <Space direction="vertical" style={{ width: "100%" }}>
        <Space wrap>
          <input aria-label="选择源码 ZIP" type="file" accept=".zip,application/zip"
            onChange={(event) => setFile(event.target.files?.[0] ?? null)} disabled={archived || upload.isPending} />
          <Button type="primary" disabled={archived || !file} loading={upload.isPending}
            onClick={() => { if (file) upload.mutate(file); }}>上传并分析</Button>
        </Space>
        {upload.isError && <Alert type="error" showIcon message={errorText(upload.error)} />}
        {tree.data?.snapshotId && <Typography.Text copyable>快照 {tree.data.snapshotId}</Typography.Text>}
        {tree.data?.warning && <Alert type="warning" showIcon message={tree.data.warning} />}
        {tree.data?.parseErrors?.map((item, index) => (
          <Typography.Text type="warning" key={`${item.path}-${index}`}>
            {item.path} {item.reason ?? item.message ?? "解析失败"}
          </Typography.Text>
        ))}
        {tree.data && <List size="small" dataSource={tree.data.targets} pagination={{ pageSize: 8 }}
          locale={{ emptyText: "没有识别到可测目标" }}
          renderItem={(target) => (
            <List.Item key={target.id} actions={!archived && tree.data?.snapshotId && target.language === "python" && target.kind === "function" ? [
              <Button key="draft" size="small" onClick={() => {
                draft.reset();
                setArgsText("[]");
                setExpectedText("");
                setTargetId(target.id);
              }}>生成 pytest 草稿</Button>,
            ] : undefined}>
              <List.Item.Meta title={target.qualifiedName}
                description={`${target.language} · ${target.path}:${target.line}`} />
            </List.Item>
          )} />}
        {draft.isSuccess && <Alert type="success" showIcon message="pytest 草稿已保存，请到测试用例审核提交。" />}
        <Modal title="生成函数返回值测试" open={!archived && targetId !== null} confirmLoading={draft.isPending}
          onCancel={() => setTargetId(null)} onOk={() => { if (targetId) draft.mutate(targetId); }}
          okButtonProps={{ disabled: !expectedText.trim() }}>
          <Space direction="vertical" style={{ width: "100%" }}>
            {draft.isError && <Alert type="error" message={errorText(draft.error)} />}
            <Typography.Text>位置参数（JSON 数组）</Typography.Text>
            <Input.TextArea value={argsText} onChange={(event) => setArgsText(event.target.value)} />
            <Typography.Text>期望返回值（JSON）</Typography.Text>
            <Input.TextArea value={expectedText} onChange={(event) => setExpectedText(event.target.value)} />
          </Space>
        </Modal>
      </Space>
    </Card>
  );
}
