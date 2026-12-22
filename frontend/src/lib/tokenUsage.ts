export interface TokenMeasurement {
  model: string;
  provider: string;
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_tokens: number;
  cache_write_tokens: number;
  reasoning_tokens: number;
  cost_usd: string | number | null;
}

export interface TokenUsageSummary {
  input_tokens: number | null;
  output_tokens: number | null;
  cache_read_tokens: number;
  cache_write_tokens: number;
  reasoning_tokens: number;
  cost_usd: string | number | null;
  turns: number;
  measured_turns: number;
  priced_turns: number;
  models: string[];
  pricing_versions: string[];
  cost_source?: string | null;
  by_model: TokenMeasurement[];
}

export interface NodeUsageStatistics {
  runs: number;
  successful_runs: number;
  failed_runs: number;
  measured_runs: number;
  priced_runs: number;
  totals: TokenUsageSummary;
  average_input_tokens: number | null;
  average_output_tokens: number | null;
  average_cost_usd: string | number | null;
}

export function tokenCount(value: number | null | undefined, compact = false): string {
  if (value == null) return "—";
  return new Intl.NumberFormat("ru-RU", {
    ...(compact ? { notation: "compact" as const, maximumFractionDigits: 1 } : { maximumFractionDigits: 0 }),
  }).format(value);
}

export function tokenCost(value: string | number | null | undefined): string {
  if (value == null) return "—";
  const amount = Number(value);
  if (!Number.isFinite(amount) || amount < 0) return "—";
  if (amount > 0 && amount < 0.0001) return "< $0.0001";
  return `≈ $${amount.toFixed(amount < 1 ? 4 : 2)}`;
}
