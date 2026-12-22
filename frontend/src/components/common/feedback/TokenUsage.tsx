import { tokenCost, tokenCount, type TokenUsageSummary } from "@/lib/tokenUsage";

export function TokenUsageBadge({ usage }: { usage: TokenUsageSummary | null }) {
  return <span className="inline-flex max-w-full flex-wrap justify-end gap-x-1.5 text-meta text-text-3 tabular-nums"
    title="Расход всего запуска, включая инструменты, планирование и реализацию. Стоимость — условный API-эквивалент, не списание подписки."
    aria-label="Токены и условная стоимость запуска">
    <span>вх {tokenCount(usage?.input_tokens, true)}</span>
    <span>вых {tokenCount(usage?.output_tokens, true)}</span>
    <span>{tokenCost(usage?.cost_usd)}</span>
    {usage && usage.measured_turns < usage.turns && <span>· частично</span>}
  </span>;
}

export function TokenUsageDetails({ usage }: { usage: TokenUsageSummary | null | undefined }) {
  if (!usage) return <p className="text-small text-text-3">Расход токенов для этого запуска не записан.</p>;
  const fields: Array<[string, string]> = [
    ["Входящие токены", tokenCount(usage.input_tokens)],
    ["Исходящие токены", tokenCount(usage.output_tokens)],
    ["Чтение кэша · входит во входящие", tokenCount(usage.cache_read_tokens)],
    ["Запись кэша · входит во входящие", tokenCount(usage.cache_write_tokens)],
    ["Рассуждения · входят в исходящие", tokenCount(usage.reasoning_tokens)],
    ["Ходы агента", tokenCount(usage.turns)],
  ];
  return <section className="min-w-0 rounded-lg border border-border bg-surface-2 p-3" aria-label="Расход этого запуска">
    <div className="flex flex-wrap items-baseline justify-between gap-2">
      <h3 className="text-note font-bold">Расход этого запуска</h3>
      <strong className="text-note tabular-nums">{tokenCost(usage.cost_usd)}</strong>
    </div>
    <dl className="mt-2 grid grid-cols-[minmax(0,1fr)_auto] gap-x-3 gap-y-1 text-small">
      {fields.map(([name, value]) => <div key={name} className="contents">
        <dt className="text-text-3">{name}</dt><dd className="text-right tabular-nums">{value}</dd>
      </div>)}
    </dl>
    {usage.models.length > 0 && <p className="mt-2 break-all text-small text-text-3">{usage.models.join(" · ")}</p>}
    {usage.by_model.length > 1 && <div className="mt-2 space-y-1 text-small">
      {usage.by_model.map(model => <div key={model.model} className="flex flex-wrap justify-between gap-x-3">
        <span className="min-w-0 break-all">{model.model}</span>
        <span className="tabular-nums">вх {tokenCount(model.input_tokens)} · вых {tokenCount(model.output_tokens)} · {tokenCost(model.cost_usd)}</span>
      </div>)}
    </div>}
    {usage.measured_turns < usage.turns && <p className="mt-2 text-small text-warning">
      Токены записаны для {usage.measured_turns} из {usage.turns} ходов. Стоимость — приблизительная оценка по доступным данным.
    </p>}
    {usage.cost_source === "text_estimate" && <p className="mt-2 text-caption text-text-3">Стоимость оценена по объёму доступного текста запроса и ответа.</p>}
    <p className="mt-2 text-caption text-text-3">Условная стоимость по тарифам модели, тарифу-аналогу или данным SDK. Это не списание с подписки. Дополнительные сборы за инструменты могут отличаться.</p>
  </section>;
}
