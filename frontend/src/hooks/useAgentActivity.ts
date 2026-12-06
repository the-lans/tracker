import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import type { ActivityPage } from "@/lib/agentActivity";

export const activityKey = (taskId: string) => ["agent-activity", taskId] as const;

export function useAgentActivity(taskId: string, nodeLogId: string, enabled = true, endpoint?: string) {
  const client = useQueryClient();
  const key = endpoint ? ["chat-activity", endpoint] : [...activityKey(taskId), nodeLogId];
  return useQuery({
    queryKey: key,
    enabled,
    queryFn: async () => {
      const previous = client.getQueryData<ActivityPage>(key);
      let after = previous?.next_after ?? 0;
      const events = new Map((previous?.events ?? []).map((e) => [e.sequence, e]));
      let page: ActivityPage;
      let pages = 0;
      do {
        page = await api.get<ActivityPage>(endpoint ?? `/tasks/${taskId}/node-logs/${nodeLogId}/activity`, { after });
        if (page.state === "deleted" || page.state === "absent") events.clear();
        for (const event of page.events) events.set(event.sequence, event);
        if (page.has_more && page.next_after <= after) throw new Error("Некорректный порядок активности");
        after = page.next_after;
      } while (page.has_more && ++pages < 20);
      return { ...page, events: [...events.values()].sort((a, b) => a.sequence - b.sequence) };
    },
    // Страховка потерянного уведомления Redis и изменения статуса без нового события.
    refetchInterval: enabled ? 2000 : false,
  });
}
