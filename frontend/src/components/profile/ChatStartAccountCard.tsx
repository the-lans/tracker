import { Card, CardTitle } from "@/components/ui/card";
import { StartLlmAccountSelect } from "@/components/common/inputs/StartLlmAccountSelect";
import { useProfile, useUpdateChatStartAccount } from "@/hooks/useProfile";
import { useLlmAccounts } from "@/hooks/useLlmAccounts";
import { startAccountOptions } from "@/lib/llmAccounts";
import { toastError } from "@/lib/errors";

export function ChatStartAccountCard() {
  const profile = useProfile();
  const accounts = useLlmAccounts();
  const update = useUpdateChatStartAccount();
  if (!profile.data) return null;
  const selected = profile.data.chat_start_llm_account_id ?? null;
  const options = startAccountOptions(accounts.data ?? [], profile.data.id, selected);
  return <Card>
    <CardTitle>LLM-аккаунт для чатов</CardTitle>
    <StartLlmAccountSelect value={selected} accounts={options.choices} label="Стартовый LLM-аккаунт для чатов"
      disabled={update.isPending || accounts.isPending || accounts.isError}
      onChange={(id) => update.mutate(id, { onError: toastError("Не удалось сохранить аккаунт для чатов") })} />
    {accounts.isError && <p role="alert" className="mt-2 text-small">Не удалось загрузить LLM-аккаунты</p>}
    {!accounts.isPending && !accounts.isError && options.own.length === 0 && <p className="mt-2 text-small text-text-3">Добавьте свой аккаунт в разделе «LLM-аккаунты».</p>}
    <p className="mt-2 text-small text-text-3">Настройка действует только для новых сессий в разделе «Чаты».
      «Автоматически» — стартовый аккаунт выберет Tracker. Выбранный вручную аккаунт используется для старта,
      если доступен; при достижении порога Tracker выбирает другой по тем же правилам, что и в задачах.
      Если доступных лимитов нет, обращение ждёт их сброса. Работающие сессии настройка не перезапускает.</p>
  </Card>;
}
