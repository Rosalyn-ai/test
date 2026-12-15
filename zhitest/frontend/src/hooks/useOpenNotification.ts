import { useQueryClient } from "@tanstack/react-query";
import { App } from "antd";
import { useNavigate } from "react-router-dom";
import { errorText } from "../api/client";
import { markNotificationRead } from "../api/resources";
import { useUiStore } from "../stores/ui";

export function useOpenNotification() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const setProject = useUiStore((state) => state.setSelectedProjectId);
  const { message } = App.useApp();

  return async (id: string) => {
    try {
      // 已读消息也必须通过服务端当前权限校验，再切换项目。
      const { data } = await markNotificationRead(id);
      if (data.projectId && data.targetId) {
        setProject(data.projectId);
        navigate(data.kind === "high" ? `/defects?id=${data.targetId}` : `/reports?run=${data.targetId}`);
      } else {
        navigate("/notifications");
      }
    } catch (error) {
      message.error(errorText(error));
    } finally {
      await queryClient.invalidateQueries({ queryKey: ["notifications"] });
    }
  };
}
