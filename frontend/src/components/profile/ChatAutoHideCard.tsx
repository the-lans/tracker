import { useState, type FormEvent } from "react";
import { toast } from "sonner";
import { Card, CardTitle } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useProfile, useUpdateChatAutoHide } from "@/hooks/useProfile";
import { toastError } from "@/lib/errors";

function AutoHideForm({ days }: { days: number }) {
  const [value, setValue] = useState(String(days));
  const update = useUpdateChatAutoHide();
  function submit(event: FormEvent) {
    event.preventDefault();
    update.mutate(Number(value), {
      onSuccess: () => toast.success("Срок автоскрытия сохранён"),
      onError: toastError("Не удалось сохранить срок автоскрытия"),
    });
  }
  return <form onSubmit={submit} className="flex min-w-0 flex-col gap-3">
    <div className="max-w-60">
      <Label htmlFor="chat-auto-hide-days">Дней без сообщений</Label>
      <Input id="chat-auto-hide-days" aria-describedby="chat-auto-hide-hint" type="number"
        min={0} max={3650} step={1} required value={value}
        disabled={update.isPending} onChange={(event) => setValue(event.target.value)} />
    </div>
    <Button type="submit" className="self-start" disabled={update.isPending}>Сохранить</Button>
  </form>;
}

export function ChatAutoHideCard() {
  const profile = useProfile();
  return <Card>
    <CardTitle>Автоматическое скрытие чатов</CardTitle>
    <p id="chat-auto-hide-hint" className="mb-3 text-small text-text-3">
      Скрывать чаты и каналы без новых сообщений. По умолчанию — 14 дней; 0 — не скрывать.
      Пустые чаты отсчитываются от даты создания. Чаты с промптом, черновиком или выполняющейся
      операцией остаются видимыми. Скрытые переписки доступны через «Показать скрытые»;
      к ним применяются общие правила хранения истории.
    </p>
    {profile.isPending && <p role="status">Загрузка настроек…</p>}
    {profile.isError && <p role="alert">Не удалось загрузить настройки</p>}
    {profile.data && <AutoHideForm key={profile.data.id} days={profile.data.chat_auto_hide_days} />}
  </Card>;
}
