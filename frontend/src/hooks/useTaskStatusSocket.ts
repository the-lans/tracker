import { useContext, useEffect, useRef } from "react";
import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { AuthContext } from "@/stores/authContext";
import { api, wsUrl } from "@/lib/apiClient";
import type { Task, TaskOutputStream, TaskSocketEvent } from "@/lib/types";

import { activityKey } from "@/hooks/useAgentActivity";

const RECONNECT_DELAY_MS = 3000;

// Вне префикса ["tasks"]: инвалидация задач не должна обнулять текст,
// который ещё генерируется.
const streamKey = (taskId: string) => ["task-stream", taskId] as const;

function applyEvent(queryClient: QueryClient, taskId: string, payload: TaskSocketEvent) {
  if (payload.type === "activity_changed") {
    void queryClient.invalidateQueries({ queryKey: activityKey(taskId) }, { cancelRefetch: false });
    return;
  }
  if (payload.type === "output_delta") {
    queryClient.setQueryData<TaskOutputStream>(streamKey(taskId), (prev) => ({
      ...prev,
      [payload.node_log_id]: (prev?.[payload.node_log_id] ?? "") + payload.text,
    }));
    return;
  }
  if (payload.type === "llm_account") {
    queryClient.setQueryData<Task | undefined>(["tasks", "detail", taskId], (prev) =>
      prev ? { ...prev, current_llm_account_id: payload.current_llm_account_id } : prev,
    );
    // Раздел 15.2: расход окон и статус нового аккаунта — свежие.
    void queryClient.invalidateQueries({ queryKey: ["llm-accounts"] });
    return;
  }
  if (payload.type === "chat") {
    // Раздел 14.4: пока агент отвечает, смена статуса и запуск недоступны.
    queryClient.setQueryData<Task | undefined>(["tasks", "detail", taskId], (prev) =>
      prev ? { ...prev, chat_active: payload.chat_active } : prev,
    );
    void queryClient.invalidateQueries({ queryKey: ["tasks", taskId, "node-logs"] });
    // Раздел 3.2: проход чата клонирует добавленные репозитории (`cloned_at`),
    // а статус `refining` при этом не меняется.
    void queryClient.invalidateQueries({ queryKey: ["tasks", taskId, "repositories"] });
    return;
  }
  queryClient.setQueryData<Task | undefined>(["tasks", "detail", taskId], (prev) =>
    prev ? { ...prev, status: payload.status } : prev,
  );
  // После остановки запроса кнопка «Готово» не ждёт следующего опроса очереди.
  void queryClient.invalidateQueries({ queryKey: ["tasks", taskId, "manual-queue"] });
  void queryClient.invalidateQueries({ queryKey: ["tasks", "list"] });
  // Раздел 18.3: счётчик «ждут решения» меняется вместе со статусом, не дожидаясь опроса.
  void queryClient.invalidateQueries({ queryKey: ["tasks", "awaiting-count"] });
  void queryClient.invalidateQueries({ queryKey: ["tasks", taskId, "node-logs"] });
  // Раздел 14.3: файлы, сохранённые агентом или скриптом, появляются без перезагрузки.
  void queryClient.invalidateQueries({ queryKey: ["tasks", taskId, "artifacts"] });
  // Пуш ветки (раздел 12) происходит вместе с переходом в `done`.
  void queryClient.invalidateQueries({ queryKey: ["tasks", taskId, "repositories"] });
}

/**
 * Подписка на `/ws/tasks/{id}/status` (раздел 15.2, 18.1 ТЗ): смена статуса
 * точечно обновляет TanStack Query кэш задачи и списка, фрагменты ответа LLM
 * копятся в кэше потока (`useTaskOutputStream`). Переподключается с
 * фиксированной задержкой при разрыве (закрытие сокета — сеть/перезапуск
 * backend — не обязательно означает, что сессия недействительна).
 */
export function useTaskStatusSocket(taskId: string | undefined) {
  const queryClient = useQueryClient();
  const auth = useContext(AuthContext);
  const userId = auth?.user?.id;
  const reconnectTimer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => {
    if (!taskId || (auth !== null && !userId)) return;
    let socket: WebSocket | null = null;
    let cancelled = false;

    function connect() {
      if (cancelled || !taskId) return;
      const current = new WebSocket(wsUrl(`/ws/tasks/${taskId}/status`));
      socket = current;
      current.onopen = () => {
        void queryClient.invalidateQueries({ queryKey: activityKey(taskId) }, { cancelRefetch: false });
      };
      current.onmessage = (event: MessageEvent<string>) => {
        try {
          applyEvent(queryClient, taskId, JSON.parse(event.data) as TaskSocketEvent);
        } catch {
          // неожиданный формат сообщения — игнорируем, следующее событие поправит состояние
        }
      };
      current.onclose = (event) => {
        if (cancelled) return;
        // Сервер закрыл доступ: перечитать сессию, без бесконечного reconnect.
        if (event.code === 4401) {
          void api.get("/auth/me").catch(() => {});
          return;
        }
        if (event.code === 4403 || event.code === 4404) return;
        reconnectTimer.current = setTimeout(connect, RECONNECT_DELAY_MS);
      };
    }

    connect();

    return () => {
      cancelled = true;
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current);
      socket?.close();
    };
  }, [taskId, queryClient, userId, auth]);
}

/** Раздел 15.2: текст ответа, пришедший по сокету, пока ход ещё идёт. */
export function useTaskOutputStream(taskId: string): TaskOutputStream {
  const { data } = useQuery<TaskOutputStream>({
    queryKey: streamKey(taskId),
    queryFn: () => ({}),
    initialData: {},
    staleTime: Infinity,
  });
  return data;
}
