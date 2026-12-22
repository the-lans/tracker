import { TaskCollapsibleCard } from "./TaskCollapsibleCard";
import { StartLlmAccountSelect } from "@/components/common/inputs/StartLlmAccountSelect";
import { useLlmAccounts } from "@/hooks/useLlmAccounts";
import { startAccountOptions } from "@/lib/llmAccounts";
import type { Task, TaskUpdateRequest } from "@/lib/types";
import { isPreLaunch } from "@/lib/taskStatusTransitions";

/**
 * Раздел 15.2: стартовый LLM-аккаунт задачи, необязательный — «Автоматически»
 * оставляет выбор трекеру (раздел 19.7). Меняется до запуска; после запуска —
 * после возврата в статус до запуска, аккаунт работы задачи выбирает воркер.
 */
export function TaskStartAccountCard({
  task,
  pending,
  onUpdate,
}: {
  task: Task;
  pending: boolean;
  onUpdate: (body: TaskUpdateRequest) => void;
}) {
  const { data: accounts } = useLlmAccounts();
  const options = accounts && startAccountOptions(accounts, task.created_by, task.llm_account_id);
  const editable = isPreLaunch(task.status);

  return (
    <TaskCollapsibleCard taskId={task.id} section="start-account" title="Стартовый LLM-аккаунт">
      <StartLlmAccountSelect value={task.llm_account_id} accounts={options?.choices ?? []}
        disabled={!editable || pending} label="Стартовый LLM-аккаунт" className="mt-2"
        onChange={(id) => onUpdate({ llm_account_id: id })} />
      {options && options.own.length > 0 && options.choices.length === 0 && (
        <div className="mt-1 text-meta text-warning-text">
          Нет активных аккаунтов: войдите в аккаунт или включите его в разделе «LLM-аккаунты».
        </div>
      )}
      <div className="mt-1 text-meta text-text-3">
        {editable
          ? "С выбранного аккаунта задача начнёт работу, если его окно лимита свободно или запущено; «Автоматически» — аккаунт выберет трекер."
          : "Сменить можно, вернув задачу в статус до запуска, — новый прогон начнётся с выбранного аккаунта."}
      </div>
    </TaskCollapsibleCard>
  );
}
