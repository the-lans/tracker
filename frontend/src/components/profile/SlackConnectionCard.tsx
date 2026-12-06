import { SlackExclusions } from "@/components/profile/SlackExclusions";
import { useState, type FormEvent } from "react";
import { Link2, RotateCcw } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Badge } from "@/components/ui/badge";
import { Card, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ConfirmDeleteButton } from "@/components/common/actions/ConfirmDeleteButton";
import { UserAvatar } from "@/components/common/avatar/UserAvatar";
import { QueryState } from "@/components/common/feedback/QueryState";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";

interface SlackConnection {
  excluded_channel_ids?: string[];
  unavailable_conversations?: string[];
  connected: boolean;
  sync_warning?: string | null;
  scopes_checked?: boolean;
  missing_scopes?: string[];
  failed_events?: number;
  display_name?: string | null;
  avatar_url?: string | null;
  team_id: string | null;
  slack_user_id: string | null;
  sync_error: string | null;
  personal_credentials: boolean;
}

function ConnectionForm({ connection }: { connection: SlackConnection }) {
  const queryClient = useQueryClient();
  const [userId, setUserId] = useState(connection.slack_user_id ?? "");
  const [token, setToken] = useState("");
  const [secret, setSecret] = useState("");
  const save = useMutation({
    mutationFn: () => api.put<SlackConnection>("/profile/slack", {
      slack_user_id: userId.trim(), token: token.trim() || null, signing_secret: secret.trim() || null,
    }),
    onSuccess: (value) => {
      setToken(""); setSecret("");
      queryClient.setQueryData(["profile", "slack"], value);
    },
    onError: toastError("Не удалось подключить Slack"),
  });
  const remove = useMutation({
    mutationFn: () => api.delete<SlackConnection>("/profile/slack"),
    onSuccess: (value) => queryClient.setQueryData(["profile", "slack"], value),
    onError: toastError("Не удалось отключить Slack"),
  });
  const retry = useMutation({
    mutationFn: () => api.post<SlackConnection>("/profile/slack/retry", {}),
    onSuccess: (value) => queryClient.setQueryData(["profile", "slack"], value),
    onError: toastError("Не удалось повторить обработку событий"),
  });
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  const busy = save.isPending || remove.isPending || retry.isPending;
  return (
    <form onSubmit={submit} className="flex min-w-0 flex-col gap-3">
      <p className="text-small text-text-2">Личное подключение: переписка и ответы доступны только вам.</p>
      {connection.connected && <div className="flex min-w-0 items-center gap-3">
        <UserAvatar name={connection.display_name || connection.slack_user_id || "Slack"} imageUrl={connection.avatar_url} />
        <div className="min-w-0">
          <p className="break-words font-semibold">{connection.display_name || connection.slack_user_id}</p>
          <p className="break-words text-small text-text-2">{connection.slack_user_id} · {connection.team_id}</p>
        </div>
      </div>}
      {connection.connected && <div className="flex min-w-0 flex-col gap-2 break-words">
        <div className="flex flex-wrap gap-2">
          <Badge tone="success">Подключение сохранено</Badge>
          <Badge tone={!connection.scopes_checked || connection.missing_scopes?.length ? "warning" : "success"}>
            {!connection.scopes_checked ? "Права не проверены" : connection.missing_scopes?.length ? "Недостаточно прав" : "Права проверены"}
          </Badge>
        </div>
        {!connection.scopes_checked && <p className="text-small text-warning-text">Права не удалось проверить. Сохраните подключение для повторной проверки.</p>}
        {!!connection.missing_scopes?.length && <p role="alert" className="text-small text-warning-text">
          Не хватает разрешений: {connection.missing_scopes.join(", ")}. Добавьте их в User Token Scopes,
          переустановите приложение Slack и сохраните актуальный токен.
        </p>}
        {!!connection.unavailable_conversations?.length && <div className="text-small text-text-3">
          <p>Известные недоступные обсуждения (повторная проверка раз в сутки):</p>
          {connection.unavailable_conversations.map(item => <p key={item} className="break-words">{item}</p>)}
        </div>}
        {connection.sync_warning && <p role="status" className="whitespace-pre-wrap break-words text-small text-warning-text">Синхронизация с пропусками: {connection.sync_warning}</p>}
        {connection.sync_error && <p role="alert" className="text-small text-danger-text">Ошибка синхронизации Slack: {connection.sync_error}</p>}
        {!!connection.failed_events && <div className="flex flex-wrap items-center gap-2">
          <Badge tone="danger">Ошибочных событий: {connection.failed_events}</Badge>
          <Button type="button" variant="secondary" disabled={busy} onClick={() => retry.mutate()}>
            <RotateCcw aria-hidden="true" /> Повторить обработку
          </Button>
        </div>}
      </div>}
      {connection.connected && <SlackExclusions key={(connection.excluded_channel_ids ?? []).join(",")} selected={connection.excluded_channel_ids ?? []} />}
      <div>
        <Label htmlFor="slack-user" required>Slack User ID</Label>
        <Input id="slack-user" required value={userId} disabled={busy}
          onChange={(event) => setUserId(event.target.value)} placeholder="U0123456789" />
      </div>
      <div>
        <Label htmlFor="slack-token" required={!connection.personal_credentials}>User OAuth Token</Label>
        <Input id="slack-token" type="password" autoComplete="off" value={token} disabled={busy}
          required={!connection.personal_credentials} onChange={(event) => setToken(event.target.value)}
          placeholder={connection.personal_credentials ? "Сохранён — ввод заменит" : "xoxp-…"} />
      </div>
      <div>
        <Label htmlFor="slack-secret" required={!connection.personal_credentials}>Signing Secret</Label>
        <Input id="slack-secret" type="password" autoComplete="off" value={secret} disabled={busy}
          required={!connection.personal_credentials} onChange={(event) => setSecret(event.target.value)}
          placeholder={connection.personal_credentials ? "Сохранён — ввод заменит" : ""} />
      </div>
      <p className="text-meta text-text-3">Секреты хранятся зашифрованными и не показываются повторно.
        Пустые поля сохраняют прежние значения. Токен проверяется при сохранении.</p>
      <p className="text-meta text-text-3">Для имён и аватаров нужны users:read, channels:read и groups:read, для реакций — reactions:read и события reaction_added/reaction_removed, для пользовательских emoji — emoji:read и emoji_changed. После добавления прав переустановите приложение в Slack.</p>
      <p className="break-all text-meta text-text-3">Адрес событий приложения Slack: {window.location.origin}/slack/events</p>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="submit" disabled={busy} className="h-auto min-h-10 whitespace-normal py-2"><Link2 aria-hidden="true" /> Сохранить и подключить Slack</Button>
        {connection.connected && <ConfirmDeleteButton kind="подключение Slack"
          name={connection.slack_user_id ?? ""} pending={busy}
          onConfirm={() => remove.mutate()} />}
      </div>
    </form>
  );
}

export function SlackConnectionCard() {
  const query = useQuery({ queryKey: ["profile", "slack"], refetchInterval: 15_000, queryFn: () => api.get<SlackConnection>("/profile/slack") });
  return (
    <Card>
      <CardTitle>Slack</CardTitle>
      <QueryState isLoading={query.isLoading} isError={query.isError} errorLabel="Не удалось загрузить подключение Slack">
        {query.data && <ConnectionForm key={`${query.data.connected}:${query.data.slack_user_id}`} connection={query.data} />}
      </QueryState>
    </Card>
  );
}
