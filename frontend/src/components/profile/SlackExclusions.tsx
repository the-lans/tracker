import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { SearchInput } from "@/components/common/inputs/SearchInput";
import { Checkbox } from "@/components/ui/checkbox";
import { Button } from "@/components/ui/button";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";

/** Исключается разговор, а не автор сообщений в остальных разговорах. */
export function SlackExclusions({ selected }: { selected: string[] }) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState(selected);
  const [search, setSearch] = useState("");
  const choices = useQuery({
    queryKey: ["profile", "slack", "conversations"],
    queryFn: () => api.get<{ id: string; name: string }[]>("/profile/slack/conversations"),
  });
  const save = useMutation({
    mutationFn: () => api.put("/profile/slack/exclusions", { channel_ids: draft }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["profile", "slack"] });
      await queryClient.invalidateQueries({ queryKey: ["chats"] });
      await queryClient.invalidateQueries({ queryKey: ["chat"] });
    },
    onError: toastError("Не удалось сохранить исключения"),
  });
  const available = choices.data ?? selected.map(id => ({ id, name: id }));
  const filtered = available.filter(choice => choice.name.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase()));
  return <fieldset className="min-w-0 space-y-2 rounded-md border border-border p-3">
    <legend className="px-1 text-small font-semibold">Исключённые чаты и каналы</legend>
    <p className="text-small text-text-3">Не загружать и не передавать модели, даже при упоминании вас. Бот в другом разрешённом чате останется в контексте.</p>
    {choices.isLoading && <p className="text-small">Загрузка списка…</p>}
    {choices.isError && <p role="alert" className="text-small text-danger-text">Не удалось получить список чатов Slack.</p>}
    <SearchInput aria-label="Поиск исключаемых чатов" placeholder="Поиск чатов и каналов…" value={search} onClear={() => setSearch("")} onChange={event => setSearch(event.target.value)} />
    {!choices.isLoading && !choices.isError && filtered.length === 0 && <p className="text-small text-text-3">Ничего не найдено</p>}
    <div className="max-h-48 overflow-y-auto">
      {filtered.map(choice => <label key={choice.id} className="flex min-h-8 min-w-0 items-center gap-2 px-1 py-0.5 text-small">
        <Checkbox className="before:-inset-1.5" checked={draft.includes(choice.id)} disabled={save.isPending}
          onCheckedChange={checked => setDraft(values => checked === true ? [...values, choice.id] : values.filter(id => id !== choice.id))} />
        <span className="min-w-0 break-words">{choice.name}</span>
      </label>)}
    </div>
    <Button type="button" variant="secondary" disabled={save.isPending || choices.isLoading} onClick={() => save.mutate()}>Сохранить исключения</Button>
  </fieldset>;
}
