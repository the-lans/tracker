import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Card, CardTitle } from "@/components/ui/card";
import { useAuth } from "@/hooks/useAuth";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";
import { UserRole } from "@/lib/types";

interface SlackConnection { connected: boolean; team_id: string | null; slack_user_id: string | null; sync_error: string | null }

export function SlackConnectionCard() {
  const { user } = useAuth();
  const queryClient = useQueryClient();
  const connection = useQuery({ queryKey: ["profile", "slack"], queryFn: () => api.get<SlackConnection>("/profile/slack") });
  const connect = useMutation({
    mutationFn: () => api.post<SlackConnection>("/profile/slack/connect"),
    onSuccess: (value) => queryClient.setQueryData(["profile", "slack"], value),
    onError: toastError("Не удалось подключить Slack"),
  });
  return (
    <Card>
      <CardTitle>Slack</CardTitle>
      {connection.isPending && <p role="status">Проверка подключения…</p>}
      {connection.isError && <p role="alert">Не удалось проверить подключение Slack</p>}
      {connection.data?.connected && <p>Подключён пользователь {connection.data.slack_user_id} · {connection.data.team_id}</p>}
      {connection.data?.sync_error && <p role="alert">Ошибка синхронизации Slack: {connection.data.sync_error}</p>}
      {connection.data && !connection.data.connected && (
        <div className="flex flex-col gap-3">
          <p>Подключите настроенный на сервере аккаунт Slack для получения сообщений в раздел «Чаты».</p>
          {user?.role === UserRole.ADMIN && <Button className="self-start" disabled={connect.isPending} onClick={() => connect.mutate()}>Подключить Slack</Button>}
        </div>
      )}
    </Card>
  );
}
