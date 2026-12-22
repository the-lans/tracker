import { useState, type FormEvent } from "react";
import { Plus } from "lucide-react";
import { TaskCollapsibleCard } from "@/components/tasks/TaskCollapsibleCard";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { TaskEnvVariableRow } from "@/components/tasks/TaskEnvVariableRow";
import { useCreateTaskEnvVariable, useTaskEnvVariables } from "@/hooks/useTaskEnvVariables";
import { toastError } from "@/lib/errors";
import { isReadOnly } from "@/lib/taskStatusTransitions";
import type { Task } from "@/lib/types";
import { EmptyState } from "@/components/common/feedback/EmptyState";
import { LoadingState } from "@/components/common/feedback/LoadingState";

/** Раздел 5, 15.2: переменные уровня задачи — приоритет над репозиторием и
 * глобальными; подставляются в момент отправки, поэтому меняются и во время
 * выполнения (кроме выполненной задачи и задачи в архиве). */
export function TaskEnvVariablesCard({ task }: { task: Task }) {
  const { data: variables, isLoading } = useTaskEnvVariables(task.id);
  const create = useCreateTaskEnvVariable(task.id);
  const [key, setKey] = useState("");
  const [value, setValue] = useState("");
  const readOnly = isReadOnly(task.status);

  function handleAdd(event: FormEvent) {
    event.preventDefault();
    create.mutate(
      { key: key.trim(), value },
      {
        onSuccess: () => {
          setKey("");
          setValue("");
        },
        onError: toastError("Не удалось добавить переменную"),
      },
    );
  }

  return (
    <TaskCollapsibleCard taskId={task.id} section="variables" title="Переменные задачи"
      actions={variables && <span>{variables.length}</span>}>
      {isLoading ? (
        <LoadingState />
      ) : variables?.length ? (
        <div className="flex flex-col">
          {variables.map((variable) => (
            <TaskEnvVariableRow
              key={variable.id}
              taskId={task.id}
              variable={variable}
              readOnly={readOnly}
            />
          ))}
        </div>
      ) : (
        <EmptyState
          compact
          title="Переменных задачи нет"
          hint="Добавьте ключ и значение ниже — переменная задачи заменит одноимённую переменную репозитория или глобальную. В промтах она подставляется как {{env.ИМЯ}}."
        />
      )}
      {!readOnly && (
        <form onSubmit={handleAdd} className="mt-2 flex flex-col gap-2">
          <div className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)] gap-2">
            <Input
              aria-label="Ключ переменной"
              placeholder="API_URL"
              className="font-mono"
              value={key}
              onChange={(event) => setKey(event.target.value)}
              required
            />
            <Input
              aria-label="Значение переменной"
              placeholder="Значение"
              value={value}
              onChange={(event) => setValue(event.target.value)}
              required
            />
          </div>
          <Button
            type="submit"
            size="sm"
            variant="secondary"
            className="self-end"
            disabled={create.isPending}
          >
            <Plus className="size-4" /> Добавить
          </Button>
        </form>
      )}
    </TaskCollapsibleCard>
  );
}
