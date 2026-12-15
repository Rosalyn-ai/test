import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Empty, Input, List, Space, Switch, Typography } from "antd";
import { useState } from "react";
import { useOpenNotification } from "../hooks/useOpenNotification";
import { errorText } from "../api/client";
import { listNotifications, markAllNotificationsRead, markNotificationRead, saveQuietHours, type QuietHours } from "../api/resources";
import { formatTime } from "../utils/format";

export function NotificationPage() {
  const queryClient = useQueryClient();
  const openNotification = useOpenNotification();
  const { message } = App.useApp();
  const [draft, setDraft] = useState<QuietHours | null | undefined>();
  const save = useMutation({
    mutationFn: saveQuietHours,
    onSuccess: async () => {
      await refresh();
      setDraft(undefined);
      message.success("已保存免打扰设置");
    },
    onError: (error) => message.error(errorText(error)),
  });
  const query = useQuery({
    queryKey: ["notifications"],
    queryFn: async () => (await listNotifications()).data,
  });
  const refresh = async () => {
    await queryClient.invalidateQueries({ queryKey: ["notifications"] });
  };
  const readOne = useMutation({
    mutationFn: (id: string) => markNotificationRead(id),
    onSuccess: refresh,
  });
  const readAll = useMutation({
    mutationFn: () => markAllNotificationsRead(),
    onSuccess: refresh,
  });
  const hours = draft === undefined ? query.data?.quietHours : draft;
  const items = query.data?.items ?? [];
  return (
    <div className="page-stack">
      <Space style={{ justifyContent: "space-between" }} wrap>
        <Typography.Title level={3} style={{ margin: 0 }}>
          通知
        </Typography.Title>
        <Button onClick={() => readAll.mutate()} disabled={!query.data?.unreadCount} loading={readAll.isPending}>
          全部标为已读
        </Button>
      </Space>
      <Space wrap>
        <Switch aria-label="免打扰" checked={!!hours} disabled={!query.data}
          onChange={(checked) => setDraft(checked ? { start: "22:00", end: "08:00" } : null)} />
        <Typography.Text>免打扰（北京时间）</Typography.Text>
        {hours && <>
          <Input type="time" aria-label="开始时间" value={hours.start} onChange={(e) => setDraft({ ...hours, start: e.target.value })} />
          <span>至</span>
          <Input type="time" aria-label="结束时间" value={hours.end} onChange={(e) => setDraft({ ...hours, end: e.target.value })} />
        </>}
        <Button type="primary" loading={save.isPending} disabled={draft === undefined}
          onClick={() => save.mutate(hours ?? null)}>保存</Button>
      </Space>
      <Typography.Text type="secondary">
        同一项目 30 秒内的同类未读提醒会合并，点击可查看最新详情。免打扰期间的提醒在时段结束后显示，高危候选即时提醒。
      </Typography.Text>
      {(readOne.error || readAll.error) && <Alert type="error" message={errorText(readOne.error ?? readAll.error)} />}
      {query.isError ? <Alert type="error" showIcon message={errorText(query.error)} /> : null}
      {!query.isLoading && items.length === 0 ? <Empty description="还没有通知。执行进入终态后会写一条。" /> : null}
      <List
        loading={query.isLoading}
        dataSource={items}
        renderItem={(item) => (
          <List.Item
            actions={[
              item.targetId && <Button key="open" type="link" onClick={() => openNotification(item.id)}>
                {item.kind === "high" ? "查看候选" : "查看报告"}
              </Button>,
              item.readAt ? (
                <Typography.Text key="read" type="secondary">
                  已读
                </Typography.Text>
              ) : (
                <Button key="mark" size="small" onClick={() => readOne.mutate(item.id)}>
                  标为已读
                </Button>
              ),
            ]}
          >
            <List.Item.Meta title={item.title} description={`${item.body} · ${formatTime(item.createdAt)}`} />
          </List.Item>
        )}
      />
    </div>
  );
}
