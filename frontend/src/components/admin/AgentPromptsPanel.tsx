import { useState } from "react";
import { MessageSquareText, Settings2 } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Textarea } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { EntityFormDialog } from "@/components/common/dialogs/EntityFormDialog";
import { SearchInput } from "@/components/common/inputs/SearchInput";
import { EmptyState } from "@/components/common/feedback/EmptyState";
import { ErrorState } from "@/components/common/feedback/ErrorState";
import { LoadingState } from "@/components/common/feedback/LoadingState";
import { SectionTitle } from "@/components/common/typography/SectionTitle";
import { useAgentPrompts, useResetAgentPrompt, useSaveAgentPrompt, type AgentPrompt } from "@/hooks/useAgentPrompts";
import { errorMessage } from "@/lib/errors";

const KIND_LABEL = { system: "Системный промпт", message: "Служебное сообщение" };
const MAX_PROMPT_CHARS = 100_000;

function PromptBadges({ item }: { item: AgentPrompt }) {
  return (
    <div className="flex flex-wrap gap-2">
      <Badge tone={item.kind === "system" ? "accent" : "info"}>{KIND_LABEL[item.kind]}</Badge>
      <Badge tone={item.overridden ? "warning" : "neutral"}>{item.overridden ? "Изменено в администрировании" : "Исходный текст"}</Badge>
    </div>
  );
}

function AgentPromptEditor({ item, onClose }: { item: AgentPrompt; onClose: () => void }) {
  const [text, setText] = useState(item.text);
  const [error, setError] = useState<string | null>(null);
  const save = useSaveAgentPrompt();
  const reset = useResetAgentPrompt();
  const pending = save.isPending || reset.isPending;

  function onError(reason: unknown) {
    setError(errorMessage(reason, "Не удалось сохранить сообщение"));
  }

  return (
    <form className="min-w-0 space-y-4" onSubmit={(event) => {
      event.preventDefault();
      setError(null);
      save.mutate({ key: item.key, text, revision: item.revision }, { onSuccess: onClose, onError });
    }}>
      <PromptBadges item={item} />
      <p className="text-small text-text-2">{item.description}</p>
      <p className="text-caption text-text-3">Тип задан назначением сообщения и не меняется. Изменения применятся при следующем создании или восстановлении сессии. Для ответа в чате — при следующем запуске «Сформировать ответ».</p>
      <div>
        <Label htmlFor="agent-prompt-text" required>Текст сообщения</Label>
        <Textarea id="agent-prompt-text" value={text} onChange={(event) => setText(event.target.value)}
          rows={14} required maxLength={MAX_PROMPT_CHARS} disabled={pending} className="max-h-[45dvh] font-mono" />
      </div>
      {Object.keys(item.variables).length > 0 && (
        <div className="space-y-1 text-small text-text-2">
          <div className="font-bold">Переменные шаблона</div>
          {Object.entries(item.variables).map(([name, description]) => (
            <div key={name} className="break-words"><code>{`{${name}}`}</code> — {description}</div>
          ))}
          <p className="text-caption text-text-3">Сохраните все переменные. Для буквальных фигурных скобок используйте двойные: {"{{"} и {"}}"}.</p>
        </div>
      )}
      <details className="text-small text-text-2">
        <summary className="cursor-pointer">Исходный текст из конфигурации</summary>
        <pre className="mt-2 max-h-60 overflow-auto whitespace-pre-wrap break-words rounded-md bg-surface-2 p-3 font-mono text-caption">{item.default_text}</pre>
      </details>
      {error && <ErrorState label={error} />}
      <div className="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="secondary" disabled={pending || !item.overridden} onClick={() => {
          setError(null);
          reset.mutate({ key: item.key, revision: item.revision }, { onSuccess: onClose, onError });
        }}>Вернуть исходный текст</Button>
        <Button type="button" variant="secondary" onClick={onClose} disabled={pending}>Отмена</Button>
        <Button type="submit" disabled={pending || !text.trim() || text === item.text}>Сохранить</Button>
      </div>
    </form>
  );
}

export function AgentPromptsPanel() {
  const { data, isLoading, isError } = useAgentPrompts();
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<AgentPrompt | null>(null);
  const query = search.trim().toLocaleLowerCase();
  const items = (data ?? []).filter((item) => [item.title, item.description, KIND_LABEL[item.kind]]
    .some((value) => value.toLocaleLowerCase().includes(query)));

  return (
    <section className="min-w-0 space-y-3">
      <SectionTitle>Промпты агента</SectionTitle>
      <p className="text-small text-text-2">Предустановленные инструкции Tracker. Можно изменить текст или вернуться к исходному значению.</p>
      <SearchInput aria-label="Поиск инструкций" placeholder="Название или тип..." value={search}
        onChange={(event) => setSearch(event.target.value)} onClear={() => setSearch("")} />
      {isLoading && <LoadingState />}
      {isError && <ErrorState label="Не удалось загрузить промпты агента" />}
      {!isLoading && !isError && items.length === 0 && <EmptyState icon={MessageSquareText} title="Инструкции не найдены" />}
      <div className="flex flex-col gap-2">
        {items.map((item) => (
          <Card key={item.key} className="flex min-w-0 items-center gap-3">
            <Settings2 className="size-4 shrink-0 text-text-2" />
            <button type="button" onClick={() => setSelected(item)} className="min-h-11 min-w-0 flex-1 text-left">
              <div className="break-words font-bold">{item.title}</div>
              <div className="my-1 break-words text-small text-text-3">{item.description}</div>
              <PromptBadges item={item} />
            </button>
          </Card>
        ))}
      </div>
      <EntityFormDialog target={selected} onClose={() => setSelected(null)} createTitle="Промпт агента"
        editTitle={selected?.title ?? "Промпт агента"} contentClassName="sm:max-w-3xl">
        {(item, close) => item && <AgentPromptEditor key={item.key} item={item} onClose={close} />}
      </EntityFormDialog>
    </section>
  );
}
