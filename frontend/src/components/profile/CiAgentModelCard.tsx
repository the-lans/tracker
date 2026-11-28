import { useState } from "react";
import { Card, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from "@/components/ui/select";
import { useCiAgentOptions, useProfile, useUpdateCiAgentModel } from "@/hooks/useProfile";
import { REASONING_EFFORT_LABEL } from "@/lib/labels";
import type { CiAgentSettings, ReasoningEffort } from "@/lib/types";
import { toastError } from "@/lib/errors";

export function CiAgentModelCard() {
  const { data: profile } = useProfile();
  const options = useCiAgentOptions();
  const update = useUpdateCiAgentModel();
  const [draft, setDraft] = useState<CiAgentSettings | null>(null);
  if (!profile) return null;
  const saved = {
    provider: profile.ci_agent_provider,
    model: profile.ci_agent_model,
    effort: profile.ci_agent_effort,
  };
  const value = draft ?? saved;
  const provider = options.data?.find((item) => item.id === value.provider);
  const valid = provider?.models.includes(value.model) && provider.efforts.includes(value.effort);
  const changed = value.provider !== saved.provider
    || value.model !== saved.model || value.effort !== saved.effort;
  const disabled = update.isPending || options.isPending || options.isError;

  return (
    <Card>
      <CardTitle>Настройки CI-агентов</CardTitle>
      <form
        className="flex flex-col gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (!valid) return;
          update.mutate(value, {
            onSuccess: () => setDraft(null),
            onError: toastError("Не удалось сохранить настройки CI-агентов"),
          });
        }}
      >
        <div className="text-small text-text-3">
          Для обоих параллельных агентов: unit-тесты с линтерами и интеграционные тесты.
          Аккаунт выбирается автоматически с учётом лимитов и закрепляется на всю сессию.
          Новые настройки действуют со следующей сессии.
        </div>
        {options.isPending && <p role="status">Загрузка доступных моделей…</p>}
        {options.isError && (
          <div role="alert">
            Не удалось загрузить модели.
            <Button type="button" variant="secondary" onClick={() => void options.refetch()}>
              Повторить
            </Button>
          </div>
        )}
        {options.data?.length === 0 && <p>Подключите LLM-аккаунт, чтобы выбрать модель CI-агентов.</p>}
        <Label htmlFor="ci-agent-provider">Провайдер CI-агентов</Label>
        <Select
          value={value.provider}
          disabled={disabled}
          onValueChange={(id) => {
            const next = options.data?.find((item) => item.id === id);
            if (next) setDraft({
              provider: id,
              model: next.models[0],
              effort: next.efforts.includes(value.effort) ? value.effort : next.efforts[0],
            });
          }}
        >
          <SelectTrigger id="ci-agent-provider">
            <SelectValue placeholder="Выберите провайдера">
              {provider?.label ?? value.provider}
            </SelectValue>
          </SelectTrigger>
          <SelectContent>
            {options.data?.map((item) => (
              <SelectItem key={item.id} value={item.id}>{item.label}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Label htmlFor="ci-agent-model">Модель для CI-агентов</Label>
        <Select
          value={value.model}
          disabled={disabled || !provider}
          onValueChange={(model) => setDraft({ ...value, model })}
        >
          <SelectTrigger id="ci-agent-model">
            <SelectValue placeholder="Выберите модель">{value.model}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {provider?.models.map((model) => (
              <SelectItem key={model} value={model}>{model}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Label htmlFor="ci-agent-effort">Уровень рассуждений CI-агентов</Label>
        <Select
          value={value.effort}
          disabled={disabled || !provider}
          onValueChange={(effort) => setDraft({ ...value, effort: effort as ReasoningEffort })}
        >
          <SelectTrigger id="ci-agent-effort">
            <SelectValue>{REASONING_EFFORT_LABEL[value.effort]}</SelectValue>
          </SelectTrigger>
          <SelectContent>
            {provider?.efforts.map((effort) => (
              <SelectItem key={effort} value={effort}>{REASONING_EFFORT_LABEL[effort]}</SelectItem>
            ))}
          </SelectContent>
        </Select>
        {options.data && options.data.length > 0 && !valid && (
          <p role="alert">
            Сохранённые параметры недоступны. Выберите доступную модель и уровень рассуждений.
          </p>
        )}
        <Button type="submit" disabled={disabled || !valid || !changed}>Сохранить</Button>
      </form>
    </Card>
  );
}
