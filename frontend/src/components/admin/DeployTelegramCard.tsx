import { useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { api } from "@/lib/apiClient";
import { toastError } from "@/lib/errors";
import { Card } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

interface Settings {
  enabled: boolean;
  waiting_enabled: boolean;
  channel: string | null;
  token_set: boolean;
  templates: Record<string, string>;
}
const PATH = "/system-settings/deploy-telegram";
const KEY = ["deploy-telegram"];
const LABELS: Record<string, string> = {
  start: "Начало",
  waiting: "Ожидание активных сессий",
  success: "Успех",
  failure: "Ошибка",
};

function SettingsForm({ initial }: { initial: Settings }) {
  const client = useQueryClient();
  const revision = useRef(0);
  const [values, setValues] = useState(initial);
  const [token, setToken] = useState("");
  const [clearToken, setClearToken] = useState(false);
  const [preview, setPreview] = useState<{ kind: string; html: string } | null>(
    null,
  );
  const variables = useQuery({
    queryKey: [...KEY, "variables"],
    queryFn: () =>
      api.get<Record<string, [string, string, string]>>(`${PATH}/variables`),
  });
  const save = useMutation({
    mutationFn: () =>
      api.put<Settings>(PATH, {
        ...values,
        token: token || null,
        clear_token: clearToken,
      }),
    onSuccess: (data) => {
      setValues(data);
      setToken("");
      setClearToken(false);
      client.setQueryData(KEY, data);
      toast.success("Настройки Telegram сохранены");
    },
    onError: toastError("Не удалось сохранить настройки Telegram"),
  });
  const showPreview = useMutation({
    mutationFn: async (kind: string) => {
      const requestedRevision = revision.current;
      const data = await api.post<{ html: string }>(`${PATH}/preview`, {
        template: values.templates[kind],
      });
      return { kind, html: data.html, revision: requestedRevision };
    },
    onSuccess: (result) => {
      if (result.revision === revision.current) setPreview(result);
    },
    onError: toastError("Не удалось построить предпросмотр"),
  });
  const sendTest = useMutation({
    mutationFn: (kind: string) =>
      api.post<{ sent: boolean }>(`${PATH}/test`, { template: values.templates[kind] }),
    onSuccess: () => toast.success("Тестовое сообщение отправлено в Telegram"),
    onError: toastError("Не удалось отправить тестовое сообщение"),
  });
  function checkTemplate(kind: string) {
    if (token.trim() || clearToken || (values.channel ?? "").trim() !== (initial.channel ?? "")) {
      toast.error("Сначала сохраните изменения токена бота и канала получателя");
      return;
    }
    if (!initial.token_set || !initial.channel) {
      toast.error("Сначала сохраните токен бота и канал получателя");
      return;
    }
    sendTest.mutate(kind);
  }
  function submit(event: FormEvent) {
    event.preventDefault();
    save.mutate();
  }
  const templates = Object.entries(values.templates);
  return (
    <form onSubmit={submit}>
      <fieldset
        disabled={save.isPending || sendTest.isPending}
        className="flex min-w-0 flex-col gap-3 disabled:opacity-70"
      >
        <Label>
          <input
            type="checkbox"
            checked={values.enabled}
            onChange={(e) =>
              setValues({ ...values, enabled: e.target.checked })
            }
          />{" "}
          Уведомлять о деплое
        </Label>
        <Label>
          <input
            type="checkbox"
            checked={values.waiting_enabled}
            onChange={(e) =>
              setValues({ ...values, waiting_enabled: e.target.checked })
            }
          />{" "}
          Одно сообщение при ожидании активных сессий
        </Label>
        <Label htmlFor="deploy-telegram-channel">Канал получателя</Label>
        <Input
          id="deploy-telegram-channel"
          value={values.channel ?? ""}
          placeholder="-1001234567890 или @channel"
          onChange={(e) => setValues({ ...values, channel: e.target.value })}
        />
        <Label htmlFor="deploy-telegram-token">
          Токен бота{values.token_set ? " — сохранён" : ""}
        </Label>
        <Input
          id="deploy-telegram-token"
          type="password"
          autoComplete="new-password"
          value={token}
          onChange={(e) => setToken(e.target.value)}
          placeholder="Пустое поле сохраняет прежний токен"
        />
        <Label>
          <input
            type="checkbox"
            checked={clearToken}
            onChange={(e) => setClearToken(e.target.checked)}
          />{" "}
          Удалить сохранённый токен
        </Label>
        <p>
          Бот должен иметь право публиковать сообщения в канале. При выключенной
          или неполной настройке сообщения не отправляются. Не более трёх
          сообщений на деплой.
        </p>
        <p>
          «Проверить» отправляет текущий шаблон с демонстрационными данными через
          сохранённые бот и канал, даже если уведомления выключены. Изменения
          токена и канала сначала сохраните.
        </p>
        <details>
          <summary>Переменные и формат шаблонов</summary>
          <p>
            Синтаксис: {"{{VARIABLE_NAME}}"}. Неизвестные переменные отклоняются.
            Недоступные значения заменяются пустой строкой. Подстановка
            однократная. Отдельная строка с {"{{ROLLBACK_RESULT}}"} скрывается,
            если откат не выполнялся. Ссылки: {"[текст](https://адрес)"};
            остальной текст отображается буквально. Длинное сообщение
            сокращается с сохранением SHA и ссылки на запуск.
          </p>
          <div
            className="max-w-full overflow-x-auto"
            role="region"
            aria-label="Переменные шаблонов уведомлений"
            tabIndex={0}
          >
            <table className="min-w-[36rem] text-left [&_td]:pr-4 [&_th]:pr-4">
              <thead>
                <tr>
                  <th>Переменная</th>
                  <th>Назначение</th>
                  <th>Пример</th>
                  <th>Доступность</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(variables.data ?? {}).map(
                  ([name, [description, example, availability]]) => (
                    <tr key={name}>
                      <td>{`{{${name}}}`}</td>
                      <td>{description}</td>
                      <td className="break-all">{example}</td>
                      <td>{availability}</td>
                    </tr>
                  ),
                )}
              </tbody>
            </table>
          </div>
        </details>
        {templates.map(([kind, text]) => (
          <div key={kind} className="flex flex-col gap-2">
            <Label htmlFor={`deploy-template-${kind}`}>
              Шаблон: {LABELS[kind]}
            </Label>
            <Textarea
              id={`deploy-template-${kind}`}
              value={text}
              maxLength={8000}
              rows={5}
              onChange={(e) => {
                revision.current += 1;
                setValues({
                  ...values,
                  templates: { ...values.templates, [kind]: e.target.value },
                });
                setPreview(null);
              }}
            />
            <div className="flex items-center gap-1 sm:gap-2">
              <Button
                type="button"
                variant="secondary"
                aria-label={`Предпросмотр: ${LABELS[kind]}`}
                disabled={showPreview.isPending}
                onClick={() => showPreview.mutate(kind)}
              >
                Предпросмотр
              </Button>
              <Button
                type="button"
                variant="secondary"
                aria-label={`Проверить: ${LABELS[kind]}`}
                disabled={sendTest.isPending}
                onClick={() => checkTemplate(kind)}
              >
                {sendTest.isPending && sendTest.variables === kind ? "Отправка…" : "Проверить"}
              </Button>
            </div>
            {preview?.kind === kind && (
              <div>
                <p>Демонстрационные данные</p>
                <div
                  className="whitespace-pre-wrap break-words"
                  dangerouslySetInnerHTML={{ __html: preview.html }}
                />
              </div>
            )}
          </div>
        ))}
        <Button
          type="submit"
          className="self-start"
          aria-label="Сохранить Telegram"
          disabled={save.isPending}
        >
          Сохранить
        </Button>
      </fieldset>
    </form>
  );
}

export function DeployTelegramCard() {
  const { data, isLoading, isError } = useQuery({
    queryKey: KEY,
    queryFn: () => api.get<Settings>(PATH),
  });
  return (
    <Card className="text-body text-text-2">
      <div className="mb-3 text-body font-bold text-text">
        Telegram: уведомления о деплое
      </div>
      {isLoading && <p>Загрузка…</p>}
      {isError && <p role="alert">Не удалось загрузить настройки Telegram</p>}
      {data && <SettingsForm initial={data} />}
    </Card>
  );
}
