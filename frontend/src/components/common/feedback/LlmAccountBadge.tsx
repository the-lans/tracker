import { Cpu } from "lucide-react";
import { useLlmAccounts, useLlmProviders } from "@/hooks/useLlmAccounts";
import { usageIsStale } from "@/lib/llmAccounts";


function usagePart(label: string, pct: string | null): string | null {
  return pct === null ? null : `${label} ${Number(pct)}%`;
}

/** Общая строка LLM-аккаунта, модели и расхода лимитов. */
export function LlmAccountBadge({ accountId, label = "Текущий LLM-аккаунт" }: { accountId?: string | null; label?: string }) {
  const { data: accounts, isPending, isError } = useLlmAccounts();
  const { data: providers } = useLlmProviders();
  const account = accounts?.find((item) => item.id === accountId);
  if (!accountId) return null;
  if (!account) return <p role="status" className="text-meta text-text-2">
    {isError ? "Не удалось загрузить LLM-аккаунт" : isPending ? "Загрузка LLM-аккаунта…" : "LLM-аккаунт недоступен"}
  </p>;
  const provider = providers?.find((item) => item.id === account.provider);
  const usage = account.reports_usage === false ? "" : [
    account.usage_5h_supported === false
      ? "5 ч: лимит отсутствует"
      : usagePart("5 ч", account.usage_5h_pct),
    account.usage_week_supported === false
      ? "нед.: лимит отсутствует"
      : usagePart("нед.", account.usage_week_pct),
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    <div
      aria-label={label}
      className="flex min-w-0 items-center gap-1.5 text-meta text-text-2"
      title={account.default_model ?? undefined}
    >
      <Cpu className="size-3.5 shrink-0 text-text-3" />
      <span className="min-w-0 break-words">
        <span className="font-bold text-text">{account.label}</span>
        {" · "}
        {provider?.label ?? account.provider}
        {account.default_model && ` · ${account.default_model}`}
        {usageIsStale(account) && <span> · данные лимитов устарели</span>}
        {usage && <span className="text-text-3"> · {usage}</span>}
      </span>
    </div>
  );
}
