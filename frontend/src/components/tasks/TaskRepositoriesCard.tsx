import { useState } from "react";
import { Check, GitBranch, Plus } from "lucide-react";
import { TaskCollapsibleCard } from "@/components/tasks/TaskCollapsibleCard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useRepositories } from "@/hooks/useRepositories";
import { useRemoveTaskRepository, useTaskRepositories, useUpdateTaskRepository } from "@/hooks/useTasks";
import { MergeStatus, type Task, type TaskRepository } from "@/lib/types";
import { REPOSITORY_ROLE_LABEL } from "@/lib/labels";
import { toastError } from "@/lib/errors";
import { isReadOnly, isTaskRepositoryRemovable, isTaskRepositoryBranchEditable } from "@/lib/taskStatusTransitions";
import { ConfirmDeleteButton } from "@/components/common/actions/ConfirmDeleteButton";
import { EmptyState } from "@/components/common/feedback/EmptyState";
import { LoadingState } from "@/components/common/feedback/LoadingState";
import { AddTaskRepositoriesDialog } from "@/components/tasks/AddTaskRepositoriesDialog";

const MERGE_STATUS_LABELS: Record<MergeStatus, string> = {
  [MergeStatus.NOT_PUSHED]: "не запушено",
  [MergeStatus.PUSHED]: "запушено",
  [MergeStatus.MERGED]: "смерджено",
  [MergeStatus.CONFLICT]: "конфликт",
};

function TaskRepositoryRow({
  task,
  taskRepository,
  name,
}: {
  task: Task;
  taskRepository: TaskRepository;
  name: string;
}) {
  const removeRepository = useRemoveTaskRepository(task.id);
  const updateRepository = useUpdateTaskRepository(task.id);
  const [branch, setBranch] = useState<string | null>(null);
  const editable = isTaskRepositoryBranchEditable(task);
  const value = editable ? branch ?? taskRepository.base_branch : taskRepository.base_branch;
  const fieldId = `repository-base-${taskRepository.id}`;

  return (
    <div className="flex flex-wrap items-center gap-2 border-t border-border py-2 first:border-t-0">
      <div className="w-full min-w-0 break-words text-note font-bold [overflow-wrap:anywhere]" title={name}>
        {name}
      </div>
      {taskRepository.cloned_at === null && <Badge>ещё не склонирован</Badge>}
      {taskRepository.rebase_requested_at && <Badge>ребейз запрошен</Badge>}
      <Badge>{REPOSITORY_ROLE_LABEL[taskRepository.role]}</Badge>
      {isTaskRepositoryRemovable(task) && (
        <ConfirmDeleteButton
          kind="репозиторий из задачи"
          name={name}
          description={`Репозиторий «${name}» будет убран из задачи. Его файлы на диске сохранятся.`}
          pending={removeRepository.isPending}
          onConfirm={() =>
            removeRepository.mutate(taskRepository.id, {
              onError: toastError("Не удалось убрать репозиторий"),
            })
          }
        />
      )}
      <form className="flex w-full min-w-0 items-end gap-2" onSubmit={(event) => {
        event.preventDefault();
        if (!editable || updateRepository.isPending || !value.trim() || value.trim() === taskRepository.base_branch) return;
        updateRepository.mutate({ id: taskRepository.id, base_branch: value.trim() }, {
          onSuccess: () => setBranch(null),
          onError: toastError("Не удалось изменить базовую ветку"),
        });
      }}>
        <div className="min-w-0 flex-1">
          <Label htmlFor={fieldId}>Базовая ветка</Label>
          <Input id={fieldId} aria-label={`Базовая ветка ${name}`} value={value}
            onChange={(event) => setBranch(event.target.value)}
            disabled={!editable || updateRepository.isPending}
            title={editable ? "Существующая ветка будет перебазирована между ходами агента" : "Задача завершена"}
          />
        </div>
        {editable && <Button type="submit" size="icon" variant="secondary"
          aria-label={`Сохранить базовую ветку ${name}`} title="Сохранить базовую ветку"
          disabled={updateRepository.isPending || !value.trim() || value.trim() === taskRepository.base_branch}>
          <Check className="size-4" />
        </Button>}
      </form>
      <div className="flex w-full min-w-0 flex-wrap items-center gap-1.5 font-mono text-meta text-text-3">
        <GitBranch className="size-3 shrink-0" />
        <span className="min-w-0 [overflow-wrap:anywhere]">
          {taskRepository.branch_name} ← {taskRepository.base_branch}
        </span>
        <span className="ml-auto font-sans">{MERGE_STATUS_LABELS[taskRepository.merge_status]}</span>
      </div>
    </div>
  );
}

export function TaskRepositoriesCard({ task }: { task: Task }) {
  const { data: taskRepositories, isLoading } = useTaskRepositories(task.id);
  const { data: repositories } = useRepositories();
  const [addOpen, setAddOpen] = useState(false);
  const namesById = new Map((repositories ?? []).map((repository) => [repository.id, repository.name]));
  const canAdd = !isReadOnly(task.status);

  return (
    <TaskCollapsibleCard
      taskId={task.id}
      section="repositories"
      title="Репозитории"
      actions={
        canAdd ? (
          <Button size="sm" variant="secondary" onClick={() => setAddOpen(true)}>
            <Plus className="size-3.5" /> Добавить
          </Button>
        ) : (
          taskRepositories && <span>{taskRepositories.length}</span>
        )
      }
    >
      {isLoading ? (
        <LoadingState />
      ) : taskRepositories?.length ? (
        <div className="flex flex-col">
          {taskRepositories.map((taskRepository) => (
            <TaskRepositoryRow
              key={taskRepository.id}
              task={task}
              taskRepository={taskRepository}
              name={namesById.get(taskRepository.repository_id) ?? taskRepository.repository_id}
            />
          ))}
        </div>
      ) : (
        <EmptyState
          compact
          title="Репозитории не привязаны"
          hint={
            canAdd
              ? "Добавьте репозитории кнопкой «Добавить» — и сейчас, и когда по ходу задачи станет ясно, какие нужны."
              : "Задача завершена: чтобы работать с другим набором репозиториев, верните её в статус до запуска или продублируйте."
          }
        />
      )}
      {canAdd && (
        <AddTaskRepositoriesDialog
          taskId={task.id}
          attachedIds={new Set((taskRepositories ?? []).map((item) => item.repository_id))}
          open={addOpen}
          onOpenChange={setAddOpen}
        />
      )}
    </TaskCollapsibleCard>
  );
}
