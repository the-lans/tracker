import { useState, type FormEvent } from "react";
import { toast } from "sonner";
import { Card, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { useProfile, useUpdateGitIdentity } from "@/hooks/useProfile";
import { toastError } from "@/lib/errors";
import type { User } from "@/lib/types";

function GitIdentityForm({ profile }: { profile: User }) {
  const [name, setName] = useState(profile.git_user_name ?? "");
  const [email, setEmail] = useState(profile.git_user_email ?? "");
  const update = useUpdateGitIdentity();
  const incomplete = Boolean(name.trim()) !== Boolean(email.trim());

  function submit(event: FormEvent) {
    event.preventDefault();
    if (incomplete || update.isPending) return;
    update.mutate({ git_user_name: name.trim() || null, git_user_email: email.trim() || null }, {
      onSuccess: (saved) => {
        setName(saved.git_user_name ?? "");
        setEmail(saved.git_user_email ?? "");
        toast.success("Автор Git-коммитов сохранён");
      },
      onError: toastError("Не удалось сохранить автора Git-коммитов"),
    });
  }

  return <form onSubmit={submit} className="flex min-w-0 flex-col gap-3">
    <div>
      <Label htmlFor="git-user-name">Имя автора Git</Label>
      <Input id="git-user-name" value={name} maxLength={200} placeholder="Ilya Vishinsky"
        disabled={update.isPending} onChange={(event) => setName(event.target.value)} />
    </div>
    <div>
      <Label htmlFor="git-user-email">Email автора Git</Label>
      <Input id="git-user-email" value={email} type="email" maxLength={254}
        placeholder="thelans@apexplay.games" disabled={update.isPending}
        onChange={(event) => setEmail(event.target.value)} />
    </div>
    {incomplete && <p role="alert" className="text-small text-danger">Укажите имя и email вместе или очистите оба поля.</p>}
    <Button type="submit" className="self-start" disabled={update.isPending || incomplete}>Сохранить</Button>
  </form>;
}

export function GitIdentityCard() {
  const profile = useProfile();
  return <Card>
    <CardTitle>Автор Git-коммитов</CardTitle>
    <p className="mb-3 text-small text-text-3">
      Имя и email для новых коммитов в репозиториях ваших задач. Изменения применяются
      при следующем запуске или между ходами агента. Прежние коммиты сохраняются.
      Пустые поля — AI Tracker &lt;tracker@localhost&gt;.
    </p>
    {profile.isPending && <p role="status">Загрузка настроек…</p>}
    {profile.isError && <p role="alert">Не удалось загрузить настройки</p>}
    {profile.data && <GitIdentityForm key={profile.data.id} profile={profile.data} />}
  </Card>;
}
