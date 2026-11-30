import { formatRelativeShort } from "@/lib/utils";
import { usageIsStale, type UsageStatus } from "@/lib/llmAccounts";

export function LlmUsageStatus({ account }: { account: UsageStatus }) {
  if (account.reports_usage === false) {
    return <span>Данные лимитов недоступны через текущую интеграцию</span>;
  }
  return (
    <span>
      {account.usage_plan && <>Тариф: {account.usage_plan} · </>}
      опрос: {formatRelativeShort(account.usage_checked_at)}
      {usageIsStale(account) && " · Данные устарели или ещё не получены"}
      {account.usage_error && <> · {account.usage_error}</>}
      {account.usage_attempted_at && account.usage_error && (
        <> · последняя попытка: {formatRelativeShort(account.usage_attempted_at)}</>
      )}
    </span>
  );
}
