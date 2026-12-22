import { Badge } from "@/components/ui/badge";
import { useState } from "react";
import { Play, Plus, Square, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { TaskCollapsibleCard } from "@/components/tasks/TaskCollapsibleCard";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { SearchSelect } from "@/components/common/inputs/SearchSelect";
import { Label } from "@/components/ui/label";
import {
  useAddLibraryPrompt,
  useRemoveLibraryPrompt,
  useRunLibraryPrompt,
  useStopManualRequest,
  useTaskLibraryPrompts,
} from "@/hooks/useTasks";
import { MANUAL_REQUEST_STATUSES } from "@/components/tasks/taskStatusMeta";
import { useLlmAvailable } from "@/hooks/useLlmAccounts";
import { errorMessage } from "@/lib/errors";
import { NO_LLM_ACCOUNT } from "@/lib/llmAccounts";
import { formatDateTime } from "@/lib/utils";
import {
  LibraryPromptRunStatus,
  NodeType,
  TaskStatus,
  type NodeItem,
  type Task,
  type TaskLibraryPromptItem,
} from "@/lib/types";
import { EmptyState } from "@/components/common/feedback/EmptyState";

const RUN_STATUS_LABEL: Record<LibraryPromptRunStatus, string> = {
  [LibraryPromptRunStatus.NEVER_RUN]: "не запускался",
  [LibraryPromptRunStatus.QUEUED]: "в очереди",
  [LibraryPromptRunStatus.RUNNING]: "выполняется",
  [LibraryPromptRunStatus.SUCCESS]: "успех",
  [LibraryPromptRunStatus.FAILED]: "ошибка",
  [LibraryPromptRunStatus.STOPPED]: "остановлен",
};

/**
 * Раздел 7.3, 15.2: таблица добавленных из библиотеки промтов задачи —
 * название, ▶/■, время последнего запуска и статус (включая `queued`).
 * ■ активна для `queued` (отмена из очереди) и `running` (прерывание).
 */
export function TaskLibraryPromptsCard({
  task,
  libraryNodes,
}: {
  task: Task;
  libraryNodes: NodeItem[];
}) {
  const { data: prompts } = useTaskLibraryPrompts(task.id);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [selectedNodeId, setSelectedNodeId] = useState<string>("");
  const addLibraryPrompt = useAddLibraryPrompt(task.id);
  const removeLibraryPrompt = useRemoveLibraryPrompt(task.id);
  const attachedNodeIds = new Set(prompts?.map((prompt) => prompt.node_id));
  const availableNodes = libraryNodes.filter((node) => !attachedNodeIds.has(node.id));
  const selectedIsAvailable = availableNodes.some((node) => node.id === selectedNodeId);
  const runLibraryPrompt = useRunLibraryPrompt(task.id);
  const stopManualRequest = useStopManualRequest(task.id);
  const acceptsRequests = MANUAL_REQUEST_STATUSES.includes(task.status);
  const llmAvailable = useLlmAvailable(task.created_by);
  const refining = task.status === TaskStatus.REFINING;

  /**
   * Раздел 3.1: без рабочего LLM-аккаунта автора промт выполнить некому —
   * доступны только скрипты; чат «Уточняется» (раздел 14.4) ведёт только агент.
   * В «Ждёт лимита» запрос встаёт в очередь (раздел 19.7).
   */
  function runBlockReason(prompt: TaskLibraryPromptItem): string | null {
    if (refining && !llmAvailable) return `${NO_LLM_ACCOUNT} — чат с агентом ведёт LLM`;
    if (!acceptsRequests && !refining) return "Сессия задачи не активна";
    if (!llmAvailable && prompt.node_type !== NodeType.SCRIPT) {
      return `${NO_LLM_ACCOUNT} — доступны только скрипты`;
    }
    return null;
  }

  function handleAdd() {
    if (!selectedIsAvailable) return;
    addLibraryPrompt.mutate(selectedNodeId, {
      onSuccess: () => {
        setPickerOpen(false);
        setSelectedNodeId("");
      },
      onError: (error) => {
        toast.error(errorMessage(error, "Не удалось добавить промт"));
      },
    });
  }

  function handleRemove(promptId: string) {
    removeLibraryPrompt.mutate(promptId, {
      onError: (error) => {
        toast.error(errorMessage(error, "Не удалось удалить промт из списка"));
      },
    });
  }

  function handleRun(taskLibraryPromptId: string) {
    runLibraryPrompt.mutate(taskLibraryPromptId, {
      onSuccess: () => toast.success("Промт поставлен на выполнение"),
      onError: (error) => {
        toast.error(errorMessage(error, "Не удалось запустить промт"));
      },
    });
  }

  function handleStop(requestId: string) {
    stopManualRequest.mutate(requestId, {
      onSuccess: () => toast.success("Промт останавливается"),
      onError: (error) => {
        toast.error(errorMessage(error, "Не удалось остановить промт"));
      },
    });
  }

  return (
    <TaskCollapsibleCard taskId={task.id} section="prompts" title="Системные промты задачи">
      <div className="flex flex-col">
        {(prompts ?? []).map((prompt) => {
          const activeRequestId = prompt.active_request_id;
          const blockReason = activeRequestId ? "Промт уже выполняется или ожидает выполнения" : runBlockReason(prompt);
          return (
            <div
              key={prompt.id}
              className="flex flex-wrap items-center gap-2 border-t border-border py-1.5 first:border-t-0"
            >
              <Button
                size="icon"
                variant="secondary"
                onClick={() => handleRun(prompt.id)}
                disabled={blockReason !== null || runLibraryPrompt.isPending}
                className="shrink-0 hover:border-accent hover:bg-accent-tint hover:text-accent"
                aria-label={`Выполнить промт ${prompt.name}`}
                title={blockReason ?? "Выполнить"}
              >
                <Play fill="currentColor" />
              </Button>
              <Button
                size="icon"
                variant="secondary"
                onClick={() => activeRequestId && handleStop(activeRequestId)}
                disabled={!activeRequestId || stopManualRequest.isPending}
                className="shrink-0 hover:border-accent hover:bg-accent-tint hover:text-accent"
                aria-label={`Остановить промт ${prompt.name}`}
                title={activeRequestId ? "Остановить" : "Нет активного запуска"}
              >
                <Square fill="currentColor" />
              </Button>
              <div className="min-w-32 flex-1">
                <div className="break-words text-note font-bold [overflow-wrap:anywhere]" title={prompt.name}>{prompt.name}</div>
                {prompt.last_run_at && (
                  <div className="text-caption text-text-3">{formatDateTime(prompt.last_run_at)}</div>
                )}
              </div>
              <Badge tone="neutral" className="shrink-0">
                {RUN_STATUS_LABEL[prompt.last_run_status]}
              </Badge>
              <Button
                size="icon"
                variant="secondary"
                onClick={() => handleRemove(prompt.id)}
                disabled={Boolean(activeRequestId) || removeLibraryPrompt.isPending || runLibraryPrompt.isPending}
                aria-label={`Удалить промт ${prompt.name} из списка`}
                title={activeRequestId ? "Сначала остановите запуск промта" : "Удалить из списка"}
              >
                <Trash2 />
              </Button>
            </div>
          );
        })}
        {prompts?.length === 0 && (
          <EmptyState
            compact
            title="Промты из библиотеки не добавлены"
            hint="Нажмите «+ Добавить промт из библиотеки» ниже — промт появится здесь, и его можно будет запускать в этой задаче кнопкой ▶."
          />
        )}
      </div>
      <Button size="sm" variant="secondary" className="mt-2" onClick={() => setPickerOpen(true)}>
        <Plus className="size-4" />
        Добавить промт из библиотеки
      </Button>

      <Dialog open={pickerOpen} onOpenChange={setPickerOpen}>
        <DialogContent className="flex flex-col overflow-hidden">
          <DialogHeader>
            <DialogTitle>Добавить промт из библиотеки</DialogTitle>
          </DialogHeader>
          <div className="flex min-h-0 flex-col">
            <Label htmlFor="task-library-prompt">Промт библиотеки</Label>
            <SearchSelect
              id="task-library-prompt"
              value={selectedIsAvailable ? selectedNodeId : null}
              options={availableNodes.map((node) => ({
                value: node.id,
                label: node.slash_name ? `${node.name} (/${node.slash_name})` : node.name,
              }))}
              onChange={(id) => setSelectedNodeId(id ?? "")}
              clearLabel="Выберите промт"
              placeholder="Название или слэш-команда"
              inlineList
              showClearOption={false}
            />
          </div>
          {libraryNodes.length > 0 && availableNodes.length === 0 && (
            <EmptyState compact title="Все промты из библиотеки уже добавлены" />
          )}
          {libraryNodes.length === 0 && (
            <EmptyState
              compact
              title="В библиотеке пока нет промтов"
              hint="Сохраните промт, слэш-команду или скрипт в разделе «Библиотека промтов» кнопкой «+ Промт» — после этого его можно будет добавить в задачу."
            />
          )}
          <DialogFooter>
            <Button variant="secondary" onClick={() => setPickerOpen(false)}>
              Отмена
            </Button>
            <Button onClick={handleAdd} disabled={!selectedIsAvailable || addLibraryPrompt.isPending}>
              Добавить
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </TaskCollapsibleCard>
  );
}

