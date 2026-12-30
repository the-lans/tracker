import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import { SESSION_ACTIVE_STATUSES } from "@/components/tasks/taskStatusMeta";
import { useInvalidatingMutation } from "@/hooks/useInvalidatingMutation";
import { RemoteControlStatus } from "@/lib/types";
import type { ArchiveFilters } from "@/lib/archive.types";
import type {
  BindPipelineRequest,
  DecisionRequest,
  LlmLimit,
  InjectionResult,
  ManualRequest,
  NodeDependent,
  NodeLog,
  TaskSessionEvent,
  NodeLogStatus,
  NodeLogTriggerType,
  QueueSummary,
  Task,
  TaskCreateRequest,
  TaskDuplicateRequest,
  TaskLibraryPrompt,
  TaskLibraryPromptItem,
  TaskCustomNodeCreateRequest,
  TaskNodeItem,
  TaskNodeUpdateRequest,
  TaskRepositoriesAddRequest,
  TaskRepository,
  TaskStatus,
  TaskUpdateRequest,
} from "@/lib/types";

/**
 * Раздел 6.5: статус моста после «Переподключить» меняет воркер, и событием
 * в WebSocket он не приходит — пока идёт переподключение, карточку задачи
 * перечитываем сами.
 */
export const BRIDGE_RECONNECT_POLL_MS = 2_000;
/**
 * Раздел 15.2: WebSocket присылает статус, только когда тот сменился с его
 * прошлой отправки. Если REST-запрос карточки попал на короткий промежуточный
 * статус (например, `in_progress` между двумя запросами разрешения), сокет
 * его не исправит — пока сессия идёт, карточку перечитываем, как журнал нод.
 */
export const ACTIVE_TASK_POLL_MS = 4_000;

function taskRefetchInterval(task: Task | undefined): number | false {
  if (task?.remote_control_status === RemoteControlStatus.RECONNECTING) return BRIDGE_RECONNECT_POLL_MS;
  if (task && (task.chat_active || SESSION_ACTIVE_STATUSES.includes(task.status))) return ACTIVE_TASK_POLL_MS;
  return false;
}

export const taskKeys = {
  all: ["tasks"] as const,
  list: (statusFilter?: string, includeArchived = false) =>
    ["tasks", "list", statusFilter ?? "all", includeArchived ? "with-archive" : "active"] as const,
  detail: (id: string) => ["tasks", "detail", id] as const,
  nodeLogs: (id: string) => ["tasks", id, "node-logs"] as const,
  repositories: (id: string) => ["tasks", id, "repositories"] as const,
  nodes: (id: string) => ["tasks", id, "nodes"] as const,
  libraryPrompts: (id: string) => ["tasks", id, "library-prompts"] as const,
  manualQueue: (id: string) => ["tasks", id, "manual-queue"] as const,
  queueSummary: ["tasks", "queue-summary"] as const,
  /** Под `all`: мутации задач (сброс статуса и т. п.) перечитывают и архив. */
  archive: (filters: ArchiveFilters) => ["tasks", "archive", filters] as const,
  llmLimit: (authorId: string) => ["tasks", "llm-limit", authorId] as const,
};

/** Раздел 14.2: без статуса список не содержит архивных задач, если их не попросить. */
export function useTasks(statusFilter?: string, { includeArchived = false } = {}) {
  return useQuery({
    queryKey: taskKeys.list(statusFilter, includeArchived),
    queryFn: () =>
      api.get<Task[]>("/tasks", {
        status_filter: statusFilter,
        include_archived: includeArchived || undefined,
      }),
    refetchInterval: 15_000,
  });
}

/** Раздел 15.1: слоты и очередь текущего пользователя — строка над списком задач. */
export function useQueueSummary() {
  return useQuery({
    queryKey: taskKeys.queueSummary,
    queryFn: () => api.get<QueueSummary>("/tasks/queue-summary"),
    refetchInterval: 15_000,
  });
}

/**
 * Раздел 15.2, 19.7: все LLM-аккаунты автора задачи на пороге — до какого
 * времени ждут его задачи; подсказка у кнопки запуска.
 */
export function useLlmLimit(authorId: string, enabled: boolean) {
  return useQuery({
    queryKey: taskKeys.llmLimit(authorId),
    queryFn: () => api.get<LlmLimit>("/tasks/llm-limit", { author_id: authorId }),
    enabled,
    refetchInterval: 60_000,
  });
}

/** Раздел 18.3: постоянный счётчик задач, ожидающих решения (для бейджа в
 * сайдбаре и колокольчика в шапке). */
export function useAwaitingDecisionCount() {
  return useQuery({
    queryKey: ["tasks", "awaiting-count"],
    queryFn: () => api.get<{ count: number }>("/tasks/awaiting-count"),
    refetchInterval: 15_000,
  });
}

export function useTask(taskId: string | undefined) {
  return useQuery({
    queryKey: taskId ? taskKeys.detail(taskId) : ["tasks", "detail", "none"],
    queryFn: () => api.get<Task>(`/tasks/${taskId}`),
    enabled: Boolean(taskId),
    refetchInterval: (query) => taskRefetchInterval(query.state.data),
  });
}

/** Раздел 15.2: сброс контекста и новые сессии — реплики ленты вместе с записями нод. */
export function useTaskSessionEvents(taskId: string) {
  return useQuery({
    // Под ключом записей нод: тот же сигнал сокета перечитывает и события.
    queryKey: [...taskKeys.nodeLogs(taskId), "session-events"],
    queryFn: () => api.get<TaskSessionEvent[]>(`/tasks/${taskId}/session-events`),
    refetchInterval: 4_000,
  });
}

export function useTaskNodeLogs(taskId: string | undefined) {
  return useQuery({
    queryKey: taskId ? taskKeys.nodeLogs(taskId) : ["tasks", "none", "node-logs"],
    queryFn: () => api.get<NodeLog[]>(`/tasks/${taskId}/node-logs`),
    enabled: Boolean(taskId),
    refetchInterval: 4_000,
  });
}

export interface NodeLogFilters {
  nodeId?: string;
  status?: NodeLogStatus;
  triggerType?: NodeLogTriggerType;
}

/** Раздел 13.4: вкладка «Логи» — история с фильтрами по ноде, статусу, источнику. */
export function useFilteredNodeLogs(taskId: string, filters: NodeLogFilters) {
  return useQuery({
    queryKey: [...taskKeys.nodeLogs(taskId), filters],
    queryFn: () =>
      api.get<NodeLog[]>(`/tasks/${taskId}/node-logs`, {
        node_id: filters.nodeId,
        status: filters.status,
        trigger_type: filters.triggerType,
      }),
    refetchInterval: 4_000,
  });
}

/** Раздел 15.1: активные сессии Claude Code задач текущего пользователя. */
export function useActiveSessions() {
  return useQuery({
    queryKey: ["tasks", "active-sessions"],
    queryFn: () => api.get<Task[]>("/tasks/active-sessions"),
    refetchInterval: 15_000,
  });
}

export function useCreateTask() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: TaskCreateRequest) => api.post<Task>("/tasks", body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useTaskRepositories(taskId: string) {
  return useQuery({
    queryKey: taskKeys.repositories(taskId),
    queryFn: () => api.get<TaskRepository[]>(`/tasks/${taskId}/repositories`),
  });
}

export function useUpdateTask(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: TaskUpdateRequest) => api.patch<Task>(`/tasks/${taskId}`, body),
    onSuccess: (task) => {
      queryClient.setQueryData(taskKeys.detail(taskId), task);
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

/** Раздел 14.2: «Перезапустить с текущей ноды» — упавшая нода выполняется заново. */
/** Раздел 14.2: «Дублировать задачу» из `done` — новая задача с копией настроек. */
export function useDuplicateTask(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: TaskDuplicateRequest) => api.post<Task>(`/tasks/${taskId}/duplicate`, body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

/** Раздел 14.2, 14.3: действия над завершённой/упавшей задачей, возвращающие её. */
function useTaskLifecycleAction(
  taskId: string,
  action: "cleanup-repositories" | "clear-context",
) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<Task>(`/tasks/${taskId}/${action}`),
    onSuccess: (task) => {
      queryClient.setQueryData(taskKeys.detail(taskId), task);
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useCleanupRepositories(taskId: string) {
  return useTaskLifecycleAction(taskId, "cleanup-repositories");
}

export function useClearContext(taskId: string) {
  return useTaskLifecycleAction(taskId, "clear-context");
}

/**
 * Раздел 14.1: ручная смена статуса — между статусами до запуска, а из
 * `failed`/`done` — со сбросом прогона.
 */
export function useChangeTaskStatus(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (toStatus: TaskStatus) =>
      api.post<Task>(`/tasks/${taskId}/status`, { to_status: toStatus }),
    onSuccess: (task) => {
      queryClient.setQueryData(taskKeys.detail(taskId), task);
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

/** Раздел 6.5: новая попытка поднять мост — статус обновит воркер. */
export function useReconnectRemoteControl(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<void>(`/tasks/${taskId}/remote-control/reconnect`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
    },
  });
}

export function useContinueAfterFailure(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<void>(`/tasks/${taskId}/continue-after-failure`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useRestartTask(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<Task>(`/tasks/${taskId}/restart`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useBindPipeline(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: BindPipelineRequest) => api.post<Task>(`/tasks/${taskId}/pipeline`, body),
    onSuccess: (task) => {
      queryClient.setQueryData(taskKeys.detail(taskId), task);
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useStartTask(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<Task>(`/tasks/${taskId}/start`),
    onSuccess: (task) => {
      queryClient.setQueryData(taskKeys.detail(taskId), task);
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}

export function useSubmitDecision(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: DecisionRequest) => api.post<void>(`/tasks/${taskId}/decision`, body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.nodeLogs(taskId) });
      void queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
    },
  });
}

export function useSubmitFreeformPrompt(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (rawPromptText: string) =>
      api.post<ManualRequest>(`/tasks/${taskId}/freeform`, { raw_prompt_text: rawPromptText }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.nodeLogs(taskId) });
      void queryClient.invalidateQueries({ queryKey: taskKeys.manualQueue(taskId) });
    },
  });
}

/** Раздел 7.3: «Влить в текущий ход» (`inject`) и «Отменить» (`inject/cancel`). */
export function useInjectManualRequest(taskId: string, action: "inject" | "inject/cancel") {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<InjectionResult>(`/tasks/${taskId}/manual-queue/${action}`),
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.manualQueue(taskId) });
      void queryClient.invalidateQueries({ queryKey: taskKeys.nodeLogs(taskId) });
    },
  });
}

export function useAddLibraryPrompt(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (nodeId: string) =>
      api.post<TaskLibraryPrompt>(`/tasks/${taskId}/library-prompts`, { node_id: nodeId }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.libraryPrompts(taskId) });
    },
  });
}

export function useRemoveLibraryPrompt(taskId: string) {
  return useInvalidatingMutation(
    (promptId: string) => api.delete(`/tasks/${taskId}/library-prompts/${promptId}`),
    [taskKeys.libraryPrompts(taskId)],
  );
}

export function useRunLibraryPrompt(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (taskLibraryPromptId: string) =>
      api.post<ManualRequest>(`/tasks/${taskId}/library-prompts/${taskLibraryPromptId}/run`),
    onSuccess: () => Promise.all([
      queryClient.invalidateQueries({ queryKey: taskKeys.nodeLogs(taskId) }),
      queryClient.invalidateQueries({ queryKey: taskKeys.libraryPrompts(taskId) }),
      queryClient.invalidateQueries({ queryKey: taskKeys.manualQueue(taskId) }),
    ]),
  });
}

/** Раздел 7.3: кнопка ■ — отмена из очереди или прерывание выполняющегося запроса. */
export function useStopManualRequest(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (requestId: string) =>
      api.post<void>(`/tasks/${taskId}/manual-queue/${requestId}/stop`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.manualQueue(taskId) });
      void queryClient.invalidateQueries({ queryKey: taskKeys.libraryPrompts(taskId) });
    },
  });
}

/** Раздел 15.2: индикатор «В очереди» — запросы, ещё не завершённые воркером. */
export function useManualQueue(taskId: string) {
  return useQuery({
    queryKey: taskKeys.manualQueue(taskId),
    queryFn: () => api.get<ManualRequest[]>(`/tasks/${taskId}/manual-queue`),
    refetchInterval: 4_000,
  });
}

export function useTaskLibraryPrompts(taskId: string) {
  return useQuery({
    queryKey: taskKeys.libraryPrompts(taskId),
    queryFn: () => api.get<TaskLibraryPromptItem[]>(`/tasks/${taskId}/library-prompts`),
    refetchInterval: 4_000,
  });
}

export function useTaskNodes(taskId: string, enabled: boolean) {
  return useQuery({
    queryKey: taskKeys.nodes(taskId),
    queryFn: () => api.get<TaskNodeItem[]>(`/tasks/${taskId}/nodes`),
    enabled,
  });
}

/** Раздел 13.3, 15.2: какие ноды берут вывод у отключаемой — для предупреждения. */
export function useTaskNodeDependents(taskId: string) {
  return useMutation({
    mutationFn: (taskNodeId: string) =>
      api.get<NodeDependent[]>(`/tasks/${taskId}/nodes/${taskNodeId}/dependents`),
  });
}

/** Раздел 13.1, 13.2: включение ноды задачи и отметка «пауза после». */
export function useUpdateTaskNode(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ taskNodeId, ...body }: TaskNodeUpdateRequest & { taskNodeId: string }) =>
      api.patch<TaskNodeItem>(`/tasks/${taskId}/nodes/${taskNodeId}`, body),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.nodes(taskId) });
    },
  });
}

/** Раздел 15.6: отрисованное описание из Jira у задачи, импортированной раньше. */
export function useRefreshJiraDescription(taskId: string) {
  return useInvalidatingMutation(
    () => api.post<Task>(`/jira/tasks/${taskId}/description`),
    [taskKeys.detail(taskId), ["tasks", taskId, "artifacts"]],
  );
}

/** Раздел 13.1: свой промт между нодами снимка задачи. */
export function useCreateTaskNode(taskId: string) {
  return useInvalidatingMutation(
    (body: TaskCustomNodeCreateRequest) => api.post<TaskNodeItem>(`/tasks/${taskId}/nodes`, body),
    [taskKeys.nodes(taskId)],
  );
}

/** Раздел 3.2: репозиторий добавляется и после создания задачи. */
export function useAddTaskRepositories(taskId: string) {
  return useInvalidatingMutation(
    (body: TaskRepositoriesAddRequest) =>
      api.post<TaskRepository[]>(`/tasks/${taskId}/repositories`, body),
    [taskKeys.repositories(taskId)],
  );
}

/** Смена базы сохраняет запрос ребейза для ближайшей безопасной точки воркера. */
export function useUpdateTaskRepository(taskId: string) {
  return useInvalidatingMutation(
    ({ id, base_branch }: { id: string; base_branch: string }) =>
      api.patch<TaskRepository>(`/tasks/${taskId}/repositories/${id}`, { base_branch }),
    [taskKeys.repositories(taskId)],
  );
}

/** Раздел 3.2: удаляется привязка без удаления файлов, пока агент не работает. */
export function useRemoveTaskRepository(taskId: string) {
  return useInvalidatingMutation(
    (taskRepositoryId: string) => api.delete(`/tasks/${taskId}/repositories/${taskRepositoryId}`),
    [taskKeys.repositories(taskId)],
  );
}

/** Раздел 3.2, 13.1: удаляется только свой промт без истории. */
export function useDeleteTaskNode(taskId: string) {
  return useInvalidatingMutation(
    (taskNodeId: string) => api.delete(`/tasks/${taskId}/nodes/${taskNodeId}`),
    [taskKeys.nodes(taskId)],
  );
}

/** Раздел 14.2: пауза/продолжение/остановка исполняет воркер — статус
 * обновится с его переходом, поэтому здесь только инвалидация. */
function useTaskControl(taskId: string, action: "pause" | "resume" | "stop" | "complete") {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<void>(`/tasks/${taskId}/${action}`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: taskKeys.detail(taskId) });
      if (action === "stop") {
        void queryClient.invalidateQueries({ queryKey: taskKeys.manualQueue(taskId) });
      }
    },
  });
}

export function usePauseTask(taskId: string) {
  return useTaskControl(taskId, "pause");
}

export function useResumeTask(taskId: string) {
  return useTaskControl(taskId, "resume");
}

export function useCompleteTask(taskId: string) {
  return useTaskControl(taskId, "complete");
}

export function useStopTask(taskId: string) {
  return useTaskControl(taskId, "stop");
}

/** Раздел 14.2: «Отменить постановку» — `queued -> new`, автозапуск выключается. */
export function useCancelQueuedTask(taskId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.post<Task>(`/tasks/${taskId}/cancel`),
    onSuccess: (task) => {
      queryClient.setQueryData(taskKeys.detail(taskId), task);
      void queryClient.invalidateQueries({ queryKey: taskKeys.all });
    },
  });
}
