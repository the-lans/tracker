import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { AUTO_ACCOUNT, AUTO_ACCOUNT_LABEL } from "@/lib/llmAccounts";
import type { LlmAccount } from "@/lib/types";

/** Общий выбор стартового аккаунта; null означает автоматический выбор. */
export function StartLlmAccountSelect({ value, accounts, onChange, disabled, label, id, className }: {
  value: string | null; accounts: LlmAccount[]; onChange: (id: string | null) => void;
  disabled?: boolean; label: string; id?: string; className?: string;
}) {
  return <Select value={value ?? AUTO_ACCOUNT} disabled={disabled}
    onValueChange={(selected) => onChange(selected === AUTO_ACCOUNT ? null : selected)}>
    <SelectTrigger id={id} aria-label={label} className={className}><SelectValue /></SelectTrigger>
    <SelectContent>
      <SelectItem value={AUTO_ACCOUNT}>{AUTO_ACCOUNT_LABEL}</SelectItem>
      {accounts.map(account => <SelectItem key={account.id} value={account.id}>{account.label}</SelectItem>)}
    </SelectContent>
  </Select>;
}
