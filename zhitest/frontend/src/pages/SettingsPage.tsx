import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Input,
  InputNumber,
  Popconfirm,
  Space,
  Statistic,
  Tag,
  Typography,
  message,
} from "antd";
import { useEffect, useState } from "react";
import { errorText } from "../api/client";
import {
  getSettingsAudit,
  getSystemSettings,
  KEEP_SECRET,
  resetSystemSettings,
  saveSystemSettings,
  type SystemSettingItem,
} from "../api/resources";
import { useCurrentUser } from "../layouts/current-user";
import { formatTime } from "../utils/format";

const GROUP_META: Record<string, { title: string; subtitle: string }> = {
  model: { title: "模型服务", subtitle: "AI 生成与用例草稿使用的模型连接参数" },
  limits: { title: "运行限额", subtitle: "会话时长与系统运行参数" },
  security: { title: "安全白名单", subtitle: "被测目标与跨域访问的安全边界" },
};

function toInputValue(item: SystemSettingItem): string | number {
  if (item.secret) return KEEP_SECRET;
  if (item.type === "int") return Number(item.value);
  return String(item.value ?? "");
}

export function SettingsPage() {
  const queryClient = useQueryClient();
  const user = useCurrentUser();
  const isAdmin = user?.role === "admin";
  const [draft, setDraft] = useState<Record<string, string | number>>({});

  const settings = useQuery({
    queryKey: ["system-settings"],
    queryFn: async () => (await getSystemSettings()).data,
    enabled: isAdmin,
  });
  const audit = useQuery({
    queryKey: ["settings-audit"],
    queryFn: async () => (await getSettingsAudit()).data.items,
    enabled: isAdmin,
  });

  const items = settings.data?.items ?? [];
  useEffect(() => {
    const next: Record<string, string | number> = {};
    for (const item of items) next[item.key] = toInputValue(item);
    setDraft(next);
  }, [settings.data]);

  const invalidate = async () => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["system-settings"] }),
      queryClient.invalidateQueries({ queryKey: ["settings-audit"] }),
    ]);
  };

  const save = useMutation({
    mutationFn: (changes: Record<string, string | number>) => saveSystemSettings(changes),
    onSuccess: async (data) => {
      message.success(data.message);
      await invalidate();
    },
    onError: (error: unknown) => message.error(errorText(error)),
  });
  const reset = useMutation({
    mutationFn: resetSystemSettings,
    onSuccess: async (data) => {
      message.success(data.message);
      await invalidate();
    },
    onError: (error: unknown) => message.error(errorText(error)),
  });

  if (!isAdmin) {
    return (
      <div className="page-stack">
        <Typography.Title level={3} style={{ margin: 0 }}>
          系统配置
        </Typography.Title>
        <Alert
          type="warning"
          showIcon
          message="需要管理员权限"
          description="模型配置、限额、白名单和系统级修改仅可由管理员进行。当前账号为成员，只能查看自己的个人设置。"
        />
      </div>
    );
  }

  const setField = (key: string, value: string | number) => setDraft((prev) => ({ ...prev, [key]: value }));

  const saveGroup = (itemList: SystemSettingItem[]) => {
    const changes: Record<string, string | number> = {};
    for (const item of itemList) {
      const next = draft[item.key];
      if (next === undefined || next === toInputValue(item)) continue;
      if (item.secret && next === KEEP_SECRET) continue;
      changes[item.key] = item.type === "int" ? Number(next) : String(next);
    }
    if (Object.keys(changes).length === 0) {
      message.info("没有需要保存的修改");
      return;
    }
    save.mutate(changes);
  };

  const groupOrder = ["model", "limits", "security"];
  const dirtyGroup = (itemList: SystemSettingItem[]) =>
    itemList.some((item) => toInputValue(item) !== draft[item.key]);

  return (
    <div className="page-stack">
      <Space direction="vertical" size={4} style={{ width: "100%" }}>
        <Typography.Title level={3} style={{ margin: 0 }}>
          系统配置
        </Typography.Title>
        <Typography.Text type="secondary">
          配置保存在服务端并对所有用户生效。模型与白名单修改后立即生效，标注「需重启」的项目在 API 服务重启后生效。
        </Typography.Text>
      </Space>

      {settings.isError ? <Alert type="error" showIcon message={errorText(settings.error)} /> : null}

      <Card title="系统概览" loading={settings.isLoading}>
        <div style={{ display: "flex", gap: 48, flexWrap: "wrap" }}>
          <Statistic title="用户数" value={settings.data?.overview.userCount ?? 0} />
          <Statistic title="项目数" value={settings.data?.overview.projectCount ?? 0} />
          <Descriptions column={1} size="small">
            <Descriptions.Item label="运行环境">{settings.data?.overview.environment ?? "—"}</Descriptions.Item>
            <Descriptions.Item label="当前身份">管理员</Descriptions.Item>
          </Descriptions>
        </div>
      </Card>

      {groupOrder.map((group) => {
        const itemList = items.filter((item) => item.group === group);
        if (itemList.length === 0) return null;
        const meta = GROUP_META[group] ?? { title: group, subtitle: "" };
        return (
          <Card
            key={group}
            title={
              <Space direction="vertical" size={0}>
                <span>{meta.title}</span>
                <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
                  {meta.subtitle}
                </Typography.Text>
              </Space>
            }
            extra={
              <Space>
                {dirtyGroup(itemList) ? <Tag color="orange">有未保存修改</Tag> : null}
                <Button
                  type="primary"
                  size="small"
                  loading={save.isPending}
                  onClick={() => saveGroup(itemList)}
                >
                  保存{meta.title}
                </Button>
              </Space>
            }
          >
            <Space direction="vertical" size={18} style={{ width: "100%" }}>
              {itemList.map((item) => (
                <div key={item.key}>
                  <Space wrap style={{ marginBottom: 4 }}>
                    <Typography.Text strong>{item.label}</Typography.Text>
                    {item.customized ? <Tag color="blue">已自定义</Tag> : <Tag>默认</Tag>}
                    {item.requiresRestart ? <Tag color="gold">需重启生效</Tag> : null}
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {item.key}
                    </Typography.Text>
                  </Space>
                  <div style={{ maxWidth: 560 }}>
                    {item.type === "int" ? (
                      <InputNumber
                        style={{ width: "100%" }}
                        value={Number(draft[item.key] ?? 0)}
                        onChange={(value) => setField(item.key, Number(value ?? 0))}
                      />
                    ) : (
                      <Input
                        style={{ width: "100%" }}
                        type={item.secret ? "password" : "text"}
                        autoComplete="off"
                        value={String(draft[item.key] ?? "")}
                        placeholder={item.secret ? "清空后回退到环境变量" : undefined}
                        onChange={(event) => setField(item.key, event.target.value)}
                      />
                    )}
                  </div>
                  <div style={{ marginTop: 4 }}>
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                      {item.description}
                    </Typography.Text>
                  </div>
                </div>
              ))}
            </Space>
          </Card>
        );
      })}

      <Card title="危险操作">
        <Space>
          <Popconfirm
            title="恢复默认配置？"
            description="将删除全部自定义配置，立即回退到环境变量 / 系统默认值。"
            okText="确认恢复"
            cancelText="取消"
            onConfirm={() => reset.mutate()}
          >
            <Button danger loading={reset.isPending}>
              恢复默认配置
            </Button>
          </Popconfirm>
          <Typography.Text type="secondary">当前有 {items.filter((item) => item.customized).length} 项自定义配置。</Typography.Text>
        </Space>
      </Card>

      <Card title="配置变更记录">
        {audit.isError ? <Alert type="error" showIcon message={errorText(audit.error)} /> : null}
        <Typography.Paragraph type="secondary" style={{ marginTop: 0 }}>
          密钥内容不会被记录，仅保存被修改的配置项名称。
        </Typography.Paragraph>
        {(audit.data ?? []).length === 0 ? (
          <Typography.Text type="secondary">暂无变更记录</Typography.Text>
        ) : (
          (audit.data ?? []).map((entry, index) => (
            <div key={`${entry.createdAt}-${index}`} style={{ marginBottom: 6, fontSize: 13 }}>
              <Typography.Text code>{entry.action}</Typography.Text>{" "}
              <Typography.Text type="secondary">
                {entry.keys?.length ? `修改项：${entry.keys.join("、")}` : "全部配置"}
              </Typography.Text>{" "}
              <Typography.Text type="secondary">· {formatTime(entry.createdAt)}</Typography.Text>
            </div>
          ))
        )}
      </Card>
    </div>
  );
}
