import { LlmAccountBadge } from "@/components/common/feedback/LlmAccountBadge";
import { useProfile } from "@/hooks/useProfile";

/** Фактический маршрут чата либо явно обозначенная настройка до первого запроса. */
export function ChatLlmAccountBadge({ accountId }: { accountId?: string | null }) {
  const profile = useProfile();
  if (accountId) return <LlmAccountBadge accountId={accountId} />;
  const start = profile.data?.chat_start_llm_account_id;
  if (start) return <div className="min-w-0">
    <span className="text-caption text-text-3">Стартовый аккаунт</span>
    <LlmAccountBadge accountId={start} label="Стартовый LLM-аккаунт" />
  </div>;
  return <p role="status" className="text-meta text-text-2">
    {profile.isPending ? "Загрузка настроек LLM…" : profile.isError ? "Не удалось загрузить настройки LLM" : "Автоматический выбор LLM-аккаунта"}
  </p>;
}
