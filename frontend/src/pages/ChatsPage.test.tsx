import { useQueryClient } from "@tanstack/react-query";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, vi } from "vitest";
import { ChatsPage } from "@/pages/ChatsPage";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

beforeEach(() => {
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith("tracker.chat-composer:")) localStorage.removeItem(key);
  }
});

async function openFields(user: ReturnType<typeof renderWithProviders>["user"]) {
  await user.click(await screen.findByRole("button", { name: "Открыть поле «Промт для ответа»" }));
  await user.click(screen.getByRole("button", { name: "Открыть поле «Черновик ответа»" }));
}

const messagePage = (items: unknown[]) => ({ items, older_cursor: null, has_more: false });

const chat = {
  id: "c1", title: "Обсуждение", draft: "Старый ответ", slack_team_id: "T1",
  generation_status: "idle", generation_error: null, generation_next_attempt_at: null,
  delivery_status: null, delivery_error: null, repository_versions: [],
};

test("значок вкладки учитывает непрочитанные чаты вне поиска", async ({ api }) => {
  document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
  const icon = document.querySelector<HTMLLinkElement>('link[rel="icon"]')!;
  api.respond("GET /chats/unread-count", { count: 1 });
  api.respond("GET /chats", [{ ...chat, unread: false }]);
  function RefreshUnread() {
    const client = useQueryClient();
    return <><button onClick={() => void client.invalidateQueries({ queryKey: ["chats"] })}>Обновить непрочитанное</button><ChatsPage /></>;
  }
  const { user, unmount } = renderWithProviders(<RefreshUnread />);
  try {
    await screen.findByRole("button", { name: "Обсуждение" });
    expect(screen.queryByLabelText("Непрочитанные сообщения")).not.toBeInTheDocument();
    await waitFor(() => expect(icon.getAttribute("href")).toBe("/favicon-unread.png"));
    const search = screen.getByRole("textbox", { name: "Поиск по чатам" });
    await user.type(search, "Обсуждение");
    expect(icon.getAttribute("href")).toBe("/favicon-unread.png");
    api.respond("GET /chats", []);
    await user.type(search, " нет совпадений");
    await waitFor(() => expect(screen.queryByRole("button", { name: "Обсуждение" })).not.toBeInTheDocument());
    expect(icon.getAttribute("href")).toBe("/favicon-unread.png");
    api.respond("GET /chats/unread-count", { count: 0 });
    await user.click(screen.getByRole("button", { name: "Обновить непрочитанное" }));
    await waitFor(() => expect(icon.getAttribute("href")).toBe("/favicon.svg"));
  } finally {
    unmount();
    icon.remove();
  }
});

test("загрузка в скоуп сразу обновляет файлы ответа", async ({ api }) => {
  const uploaded = { path: "output/uploads/id/report.pdf", name: "report.pdf" };
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/files", () => {
    api.respond("GET /chats/c1/outputs", [uploaded]);
    return uploaded;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await user.click(await screen.findByText("Файлы ответа"));
  expect(screen.getByText("Файлов пока нет.")).toBeVisible();
  await user.upload(
    screen.getByLabelText("Загрузить файл в «Файлы ответа» — выбор файла", { selector: "input" }),
    new File(["document"], "report.pdf", { type: "application/pdf" }),
  );
  expect(await screen.findByRole("link", { name: "report.pdf" })).toHaveAttribute(
    "href", "/api/chats/c1/files?path=output%2Fuploads%2Fid%2Freport.pdf",
  );
  expect(screen.getByText("Файлы ответа (1)")).toBeVisible();
  expect(api.queriesOf("POST /chats/c1/files")).toEqual([{ attach_to_prompt: "false" }]);
  expect(api.mutations().filter(request => request.path.endsWith("/send"))).toHaveLength(0);
});

test("показывает историю, недоступное вложение и сохраняет черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", [{ path: "output/result.txt", name: "result.txt" }]);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "m1", author: "U2", content: "Вопрос",
    attachments: [{ id: "f1", name: "a.txt", status: "expired", error: "Срок хранения файла истёк" }] }]));
  api.respond("PUT /chats/c1/draft", { ...chat, draft: "Новый ответ" });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(await screen.findByText(/Срок хранения файла истёк/)).toBeVisible();
  expect(screen.getByRole("link", { name: "result.txt" })).toHaveAttribute("href", "/api/chats/c1/files?path=output%2Fresult.txt");
  const draft = screen.getByLabelText("Черновик ответа");
  await user.clear(draft);
  await user.type(draft, "Новый ответ");
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "PUT", path: "/chats/c1/draft", body: { draft: "Новый ответ", expected_draft: "Старый ответ" } }));
});

test("не позволяет повторить отправку с неизвестным результатом", async ({ api }) => {
  const uncertain = { ...chat, delivery_status: "unknown" };
  api.respond("GET /chats", [uncertain]);
  api.respond("GET /chats/c1", uncertain);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(await screen.findByRole("alert")).toHaveTextContent("Результат предыдущей отправки неизвестен");
  expect(screen.getByRole("button", { name: "Отправить в Slack" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Сообщение отправлено" })).toBeEnabled();
});

test("разделяет личные диалоги и треды каналов, выделяет выбранный чат", async ({ api }) => {
  const personal = { ...chat, id: "personal", title: "Личный диалог", slack_thread_ts: "" };
  const channel = { ...chat, id: "channel", title: "Обсуждение релиза", slack_thread_ts: "123.456" };
  const local = { ...chat, id: "local", title: "Локальная заметка", slack_team_id: null, slack_thread_ts: null };
  api.respond("GET /chats", [personal, channel, local]);
  api.respond("GET /chats/channel", channel);
  api.respond("GET /chats/channel/messages/page", messagePage([]));
  api.respond("GET /chats/channel/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  const personalGroup = await screen.findByRole("region", { name: "Личные" });
  const channelsGroup = screen.getByRole("region", { name: "Каналы" });
  expect(within(personalGroup).getByRole("button", { name: "Личный диалог" })).toBeVisible();
  expect(within(personalGroup).getByRole("button", { name: "Локальная заметка" })).toBeVisible();
  expect(within(personalGroup).queryByRole("button", { name: "Обсуждение релиза" })).not.toBeInTheDocument();
  const selected = within(channelsGroup).getByRole("button", { name: "Обсуждение релиза" });
  await user.click(selected);
  expect(selected).toHaveAttribute("aria-pressed", "true");
  expect(await screen.findByRole("heading", { name: "Обсуждение релиза" })).toBeVisible();
});

test("показывает имя и аватар Slack с запасным ID для недоступного профиля", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", messagePage([
    { id: "m1", author: "U2", author_name: "Анна Иванова", author_avatar_url: "https://avatars.slack-edge.com/a.png", content: "Привет", attachments: [] },
    { id: "m2", author: "U3", author_name: null, author_avatar_url: null, content: "Вопрос", attachments: [] },
  ]));
  const { user, container } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(await screen.findByText("Анна Иванова")).toBeVisible();
  expect(screen.queryByText("U2")).not.toBeInTheDocument();
  expect(screen.getByText("U3", { selector: "span" })).toBeVisible();
  expect(container.querySelector('img[src="https://avatars.slack-edge.com/a.png"]')).toBeInTheDocument();
});

test.for(["", "Составь короткий ответ"])("генерация сохраняет промпт и блокирует повторный запуск: %s", async (prompt, { api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "m1", author: "U2", content: "Когда релиз?", attachments: [] }]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/generate", () => {
    const queued = { ...chat, reply_prompt: prompt, generation_status: "queued" };
    api.respond("GET /chats/c1", queued);
    return queued;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  await user.click(screen.getByRole("button", { name: "Свернуть поле «Черновик ответа»" }));
  expect(screen.queryByRole("textbox", { name: "Черновик ответа" })).toBeNull();
  if (prompt) {
    api.respond("PUT /chats/c1/draft", { ...chat, reply_prompt: prompt });
    await user.type(screen.getByLabelText("Промт для ответа"), prompt);
  }
  const generate = await screen.findByRole("button", { name: "Сформировать ответ" });
  expect(generate).toBeEnabled();
  await user.click(generate);
  expect(screen.getByRole("textbox", { name: "Черновик ответа" })).toBeVisible();
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "POST", path: "/chats/c1/generate", body: { prompt } }));
  expect(screen.getByLabelText("Промт для ответа")).toHaveValue(prompt);
  expect(generate).toBeDisabled();
});

test("поиск использует общую строку с очисткой", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  const { user } = renderWithProviders(<ChatsPage />);
  const search = screen.getByLabelText("Поиск по чатам");
  await user.type(search, "релиз");
  expect(search).toHaveValue("релиз");
  await user.click(screen.getByRole("button", { name: "Очистить поиск" }));
  expect(search).toHaveValue("");
});

test("картинка открывается в просмотрщике, документы и недоступные файлы остаются ссылками", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "m1", author: "U2", content: "Вложения", attachments: [
    { id: "f1", name: "макет.png", path: "slack/F1.png", status: "available" },
    { id: "f2", name: "документ.pdf", path: "slack/F2.pdf", status: "available" },
    { id: "f3", name: "старый.png", path: "slack/F3.png", status: "expired", error: "Срок хранения файла истёк" },
    { id: "f4", name: "схема.svg", path: "slack/F4.svg", status: "available" },
  ] }]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const image = await screen.findByRole("button", { name: "Открыть изображение макет.png" });
  expect(screen.getAllByRole("button", { name: /Открыть изображение/ })).toHaveLength(1);
  expect(screen.getByRole("link", { name: "документ.pdf" })).toHaveAttribute("download");
  expect(screen.getByRole("link", { name: "старый.png" })).toHaveAttribute("download");
  expect(screen.getByText(/Вложение недоступно · Срок хранения/)).toHaveClass("bg-warning-tint");
  await user.click(image);
  expect(within(screen.getByRole("dialog")).getByRole("img", { name: "макет.png" })).toHaveAttribute("src", "/api/chats/c1/files?path=slack%2FF1.png&preview=true");
});


test("новое сообщение не сдвигает чтение истории, стрелка возвращает вниз", async ({ api }) => {
  const first = { id: "m1", author: "U2", content: "Старое сообщение", attachments: [] };
  const next = { id: "m2", author: "U1", content: "Новый ответ", attachments: [] };
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([first]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/send", next);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  await screen.findByText("Старое сообщение");
  const feed = screen.getByRole("region", { name: "История сообщений" });
  Object.defineProperties(feed, {
    scrollHeight: { value: 2400, configurable: true },
    clientHeight: { value: 400, configurable: true },
  });
  // Сначала браузер сообщает размеры и открывает ленту у конца.
  feed.scrollTop = 2000;
  fireEvent.scroll(feed);
  const scroll = vi.spyOn(feed, "scrollTo");
  feed.scrollTop = 500;
  fireEvent.scroll(feed);
  expect(screen.getByRole("button", { name: "Перейти в конец ленты" })).toBeVisible();
  api.respond("GET /chats/c1/messages/page", messagePage([first, next]));
  await user.click(screen.getByRole("button", { name: "Отправить в Slack" }));
  const jump = await screen.findByRole("button", { name: "Новые сообщения — перейти в конец" });
  expect(feed.scrollTop).toBe(500);
  expect(scroll).not.toHaveBeenCalled();
  await user.click(jump);
  expect(scroll).toHaveBeenCalledWith({ top: 2400 });
  expect(screen.queryByTestId("unseen-dot")).not.toBeInTheDocument();
});

test("разворачивает переписку и закрывает по Escape, сохраняя черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "m1", author: "U2", content: "Контекст переписки", attachments: [] }]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const draft = await screen.findByLabelText("Черновик ответа");
  await user.clear(draft);
  await user.type(draft, "Несохранённый черновик");
  await user.click(screen.getByRole("button", { name: "Развернуть ленту на весь экран" }));
  expect(screen.getByRole("button", { name: "Свернуть ленту" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByText("Контекст переписки")).toBeVisible();
  const panel = screen.getByRole("region", { name: "Переписка" });
  expect(within(panel).getByLabelText("Промт для ответа")).toBeVisible();
  expect(within(panel).getByLabelText("Черновик ответа")).toHaveValue("Несохранённый черновик");
  expect(within(panel).getByRole("button", { name: "Сформировать ответ" })).toBeVisible();
  expect(within(panel).getByRole("button", { name: "Отправить в Slack" })).toBeVisible();
  await user.keyboard("{Escape}");
  expect(screen.getByRole("button", { name: "Развернуть ленту на весь экран" })).toHaveAttribute("aria-pressed", "false");
  expect(draft).toHaveValue("Несохранённый черновик");
  expect(api.mutations()).toEqual([]);
});

test("в закреплённом блоке поля меняют высоту синхронно в обе стороны", async ({ api }) => {
  vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener: () => {}, removeEventListener: () => {} }));
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  await user.click(screen.getByRole("button", { name: "Развернуть ленту на весь экран" }));
  const prompt = screen.getByLabelText("Промт для ответа");
  const draft = screen.getByLabelText("Черновик ответа");
  for (const field of [prompt, draft]) {
    vi.spyOn(field, "getBoundingClientRect").mockImplementation(() => ({ height: Number.parseFloat(field.style.height) || 64 }) as DOMRect);
  }
  screen.getByRole("button", { name: "Изменить высоту поля промпта" }).focus();
  await user.keyboard("{ArrowUp}");
  expect(prompt).toHaveStyle({ height: "88px" });
  expect(draft).toHaveStyle({ height: "88px" });
  screen.getByRole("button", { name: "Изменить высоту поля черновика" }).focus();
  await user.keyboard("{ArrowDown}");
  expect(prompt).toHaveStyle({ height: "64px" });
  expect(draft).toHaveStyle({ height: "64px" });
});

test("показывает реакции Slack под сообщением, скрывает их у удалённых сообщений", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", messagePage([
    { id: "m1", author: "U2", content: "Сообщение с реакцией", attachments: [], reactions: [{ name: "thumbsup", count: 7 }] },
    { id: "m2", author: "U3", content: "Удалено", attachments: [], deleted: true, reactions: [{ name: "heart", count: 1 }] },
  ]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(await screen.findByLabelText("thumbsup: 7")).toBeVisible();
  expect(screen.queryByLabelText("heart: 1")).not.toBeInTheDocument();
  expect(api.mutations()).toEqual([]);
});

test("ручка учитывает удержание конца переписки, а не только полноэкранный режим", async ({ api }) => {
  // Проверяем незакреплённую компоновку независимо от viewport по умолчанию в jsdom.
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} }));
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const handle = screen.getByRole("button", { name: "Изменить высоту поля промпта" });
  expect(handle).toHaveClass("bottom-0");
  await user.click(screen.getByRole("button", { name: "Развернуть ленту на весь экран" }));
  expect(screen.getByRole("button", { name: "Изменить высоту поля промпта" })).toHaveClass("top-0");
  const feed = screen.getByRole("region", { name: "История сообщений" });
  Object.defineProperties(feed, {
    scrollHeight: { value: 2400, configurable: true },
    clientHeight: { value: 600, configurable: true },
  });
  feed.scrollTop = 1800;
  fireEvent.scroll(feed);
  feed.scrollTop = 1400;
  fireEvent.scroll(feed);
  expect(screen.getByRole("button", { name: "Изменить высоту поля промпта" })).toHaveClass("bottom-0");
});

test("показывает аккаунт выбранного чата справа от заголовка страницы", async ({ api }) => {
  const selected = { ...chat, llm_account_id: "a1" };
  api.respond("GET /chats", [selected]);
  api.respond("GET /chats/c1", selected);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /llm-accounts", [{ id: "a1", label: "Codex — netsneuro@gmail.com", provider: "openai", default_model: "gpt-6.1-sol", reports_usage: true, usage_5h_pct: "0", usage_week_pct: "6" }]);
  api.respond("GET /llm-accounts/providers", [{ id: "openai", label: "Codex (OpenAI)" }]);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const badge = await screen.findByLabelText("Текущий LLM-аккаунт");
  expect(badge).toHaveTextContent("Codex — netsneuro@gmail.com · Codex (OpenAI) · gpt-6.1-sol");
  expect(badge).toHaveTextContent("5 ч 0% · нед. 6%");
  expect(badge.closest("[role=region]")).toBeNull();
});

test.for(["Почему выбран этот подход?", "  Почему выбран этот подход?  "])("локальный промпт очищается после отправки без потери черновика: %s", async (text, { api }) => {
  const queued = { ...chat, generation_status: "queued", generation_mode: "discussion" };
  api.respond("GET /chats", [chat]); api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([])); api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/generate", queued);
  let persisted = { ...chat, reply_prompt: "" };
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    const value = body as { draft?: string; prompt?: string };
    persisted = { ...persisted, draft: value.draft ?? persisted.draft, reply_prompt: value.prompt ?? persisted.reply_prompt };
    return persisted;
  });
  api.respond("GET /chats/c1", () => persisted);
  api.respond("POST /chats/c1/generate", () => ({ ...persisted, generation_status: "queued", generation_mode: "discussion" }));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const action = await screen.findByRole("button", { name: "Обсудить в чате" });
  expect(action).toBeDisabled();
  await user.type(screen.getByLabelText("Промт для ответа"), text);
  const draft = screen.getByLabelText("Черновик ответа");
  await user.clear(draft); await user.type(draft, "Не терять этот черновик");
  await user.click(action);
  await expect.poll(() => api.mutations().filter(request => request.method === "POST")).toEqual([{
    method: "POST", path: "/chats/c1/generate", body: { prompt: "Почему выбран этот подход?", mode: "discussion" },
  }]);
  expect(draft).toHaveValue("Не терять этот черновик");
  await user.click(screen.getByRole("button", { name: "Открыть поле «Промт для ответа»" }));
  expect(screen.getByLabelText("Промт для ответа")).toHaveValue("");
});

test("поля изначально свёрнуты и сохраняют текст и высоту после повторного раскрытия", async ({ api }) => {
  api.respond("GET /chats", [chat]); api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([])); api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(screen.queryByRole("textbox", { name: "Промт для ответа" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Сформировать ответ" })).toBeNull();
  expect(screen.queryByRole("textbox", { name: "Черновик ответа" })).toBeNull();
  await waitFor(() => expect(
    screen.getByRole("button", { name: "Открыть поле «Черновик ответа»" }),
  ).toHaveTextContent("Старый ответ"));
  await user.click(screen.getByRole("button", { name: "Открыть поле «Промт для ответа»" }));
  const field = screen.getByRole("textbox", { name: "Промт для ответа" });
  expect(field).toHaveFocus();
  await user.type(field, "Сохрани вопрос");
  const handle = screen.getByRole("button", { name: "Изменить высоту поля промпта" });
  handle.focus(); await user.keyboard("{ArrowDown}");
  const height = field.style.height;
  await user.click(screen.getByRole("button", { name: "Свернуть поле «Промт для ответа»" }));
  expect(screen.queryByRole("textbox", { name: "Промт для ответа" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Открыть поле «Промт для ответа»" }));
  expect(field).toHaveValue("Сохрани вопрос");
  expect(field.style.height).toBe(height);
  expect(api.mutations()).toEqual([]);
});

test("глазик скрывает чат, сохраняя открытый несохранённый черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]); api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([])); api.respond("GET /chats/c1/outputs", []);
  api.respond("PUT /chats/c1/visibility", (body: unknown) => {
    const next = {...chat, hidden: (body as {hidden:boolean}).hidden};
    api.respond("GET /chats", next.hidden ? [] : [chat]);
    api.respond("GET /chats/c1", next);
    return next;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", {name:"Обсуждение"}));
  await user.click(screen.getByRole("button", {name:"Открыть поле «Черновик ответа»"}));
  const draft = screen.getByRole("textbox",{name:"Черновик ответа"});
  await user.type(draft, " — не потерять");
  await user.click(screen.getByRole("button",{name:"Скрыть чат «Обсуждение»"}));
  await waitFor(() => expect(screen.queryByRole("button",{name:"Обсуждение"})).toBeNull());
  expect(screen.getByText("Скрытый чат")).toBeVisible();
  expect(draft).toHaveValue("Старый ответ — не потерять");
  await user.click(screen.getByRole("button",{name:"Вернуть чат в список"}));
  expect(await screen.findByRole("button",{name:"Обсуждение"})).toBeVisible();
  expect(draft).toHaveValue("Старый ответ — не потерять");
  expect(api.mutations().map(item=>item.body)).toEqual([{hidden:true},{hidden:false}]);
});

test("переключатель показывает скрытые чаты, открытие не возвращает их в список", async ({ api }) => {
  const hidden = {...chat,hidden:true};
  api.respond("GET /chats", []); api.respond("GET /chats/c1", hidden);
  api.respond("GET /chats/c1/messages/page", messagePage([])); api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  const toggle = screen.getByRole("switch",{name:"Показать скрытые"});
  expect(toggle).not.toBeChecked();
  api.respond("GET /chats", [hidden]);
  await user.click(toggle);
  await user.click(await screen.findByRole("button",{name:"Обсуждение"}));
  expect(toggle).toBeChecked();
  expect(screen.getByText("Скрытый чат")).toBeVisible();
  expect(api.mutations()).toEqual([]);
  expect(api.queriesOf("GET /chats").at(-1)).toMatchObject({include_hidden:"true"});
  expect(screen.getByRole("button",{name:"Вернуть чат «Обсуждение» в список"})).toBeVisible();
});

test("ошибка отправки сохраняет текст и прикреплённые файлы", async ({ api }) => {
  const attached = { ...chat, draft_attachments: ["output/report.pdf"] };
  api.respond("GET /chats", [attached]);
  api.respond("GET /chats/c1", attached);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/send", { error: { status: 503, message: "Нет связи со Slack" } });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  await user.click(screen.getByRole("button", { name: "Отправить в Slack" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Отправить в Slack" })).toBeEnabled());
  expect(screen.getByLabelText("Черновик ответа")).toHaveValue(chat.draft);
  expect(screen.getByRole("list", { name: "Вложения черновика" })).toBeVisible();
});

test("после отправки очищает черновик и вложения до обновления сервера", async ({ api }) => {
  const attached = { ...chat, draft_attachments: ["output/report.pdf"] };
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", attached);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("PUT /chats/c1/draft", { ...attached, draft: "Новый ответ" });
  api.respond("POST /chats/c1/send", { id: "sent", content: "Новый ответ", author: "Я" });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const draft = screen.getByRole("textbox", { name: "Черновик ответа" });
  await user.clear(draft);
  await user.type(draft, "Новый ответ");
  expect(screen.getByRole("list", { name: "Вложения черновика" })).toBeVisible();
  let release: ((value: typeof chat) => void) | undefined;
  api.respond("GET /chats/c1", () => new Promise<typeof chat>((resolve) => { release = resolve; }));
  await user.click(screen.getByRole("button", { name: "Отправить в Slack" }));
  await user.click(await screen.findByRole("button", { name: "Открыть поле «Черновик ответа»" }));
  expect(screen.getByRole("textbox", { name: "Черновик ответа" })).toHaveValue("");
  expect(screen.getByRole("button", { name: "Отправить в Slack" })).toBeDisabled();
  expect(screen.queryByRole("list", { name: "Вложения черновика" })).not.toBeInTheDocument();
  release?.({ ...chat, draft: "" });
  await waitFor(() => expect(draft).toHaveValue(""));
});

test("сбрасывает контекст личного чата только после подтверждения, сохраняя историю", async ({ api }) => {
  const personal = { ...chat, slack_thread_ts: "" };
  api.respond("GET /chats", [personal]);
  api.respond("GET /chats/c1", personal);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "m1", author: "U2", content: "Старая история", attachments: [] }]));
  api.respond("GET /chats/c1/outputs", []);
  const reset = { ...personal, context_started_at: "2026-12-03T21:00:00Z" };
  api.respond("POST /chats/c1/reset-context", () => {
    api.respond("GET /chats/c1", reset);
    return reset;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const marker = await screen.findByRole("group", { name: "Контекст переписки" });
  await user.click(within(marker).getByRole("button", { name: "Сбросить контекст" }));
  expect(api.mutations()).toEqual([]);
  expect(screen.getByRole("dialog")).toHaveTextContent("История переписки и черновик сохранятся");
  await user.click(screen.getByRole("button", { name: "Начать заново" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "POST", path: "/chats/c1/reset-context", body: undefined }));
  expect(await screen.findByText(/Контекст с/)).toBeVisible();
  expect(screen.getByText("Старая история")).toBeVisible();
});

test("не предлагает сброс контекста в треде канала", async ({ api }) => {
  const channel = { ...chat, slack_thread_ts: "123.456" };
  api.respond("GET /chats", [channel]);
  api.respond("GET /chats/c1", channel);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await screen.findByRole("heading", { name: "Обсуждение" });
  expect(screen.queryByRole("button", { name: "Сбросить контекст" })).not.toBeInTheDocument();
});

test("блокирует сброс контекста во время генерации", async ({ api }) => {
  const active = { ...chat, slack_thread_ts: "", generation_status: "running" };
  api.respond("GET /chats", [active]);
  api.respond("GET /chats/c1", active);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const buttons = await screen.findAllByRole("button", { name: "Сбросить контекст" });
  expect(buttons).toHaveLength(2);
  for (const button of buttons) expect(button).toBeDisabled();
});

test("помещает кнопку в начало дня, сохраняя утренние сообщения до нажатия", async ({ api }) => {
  const personal = { ...chat, slack_thread_ts: "", context_started_at: "2026-12-03T21:00:00Z" };
  api.respond("GET /chats", [personal]);
  api.respond("GET /chats/c1", personal);
  api.respond("GET /chats/c1/messages/page", messagePage([
    { id: "old", author: "U2", content: "До сброса", created_at: "2026-12-03T20:59:59Z", received_at: "2026-12-03T20:59:59Z", attachments: [] },
    { id: "late", author: "U2", content: "После сброса", created_at: "2026-12-04T05:00:00Z", received_at: "2026-12-04T05:00:00Z", attachments: [] },
  ]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const feed = await screen.findByRole("region", { name: "История сообщений" });
  const marker = within(feed).getByRole("group", { name: "Контекст переписки" });
  const before = within(feed).getByText("До сброса");
  const after = within(feed).getByText("После сброса");
  expect(before.compareDocumentPosition(marker) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(marker.compareDocumentPosition(after) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(marker).getByRole("button", { name: "Сбросить контекст" })).toBeVisible();
});

test("разделяет дни с сообщениями и показывает время справа от автора", async ({ api }) => {
  const first = new Date(2026, 11, 1, 9, 10).toISOString();
  const sameDay = new Date(2026, 11, 1, 10, 20).toISOString();
  const nextDay = new Date(2026, 11, 3, 11, 30).toISOString();
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", messagePage([
    { id: "m1", author: "U2", author_name: "Анна Иванова", content: "Первый вопрос", created_at: first, attachments: [] },
    { id: "m2", author: "U3", author_name: "Илья", content: "Ответ", created_at: sameDay, attachments: [] },
    { id: "m3", author: "U2", author_name: "Анна Иванова", content: "Следующий вопрос", created_at: nextDay, attachments: [] },
  ]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const feed = await screen.findByRole("region", { name: "История сообщений" });
  const separators = within(feed).getAllByRole("separator");
  expect(separators).toHaveLength(2);
  expect(separators[0]).toHaveTextContent("1 декабря");
  expect(separators[1]).toHaveTextContent("3 декабря");
  expect(within(feed).queryByText(/^2 декабря/)).not.toBeInTheDocument();
  const author = within(feed).getAllByText("Анна Иванова")[0]!;
  const header = author.parentElement!;
  const time = within(header).getByText("09:10");
  expect(time.tagName).toBe("TIME");
  expect(time).toHaveAttribute("datetime", first);
  expect(author.nextElementSibling).toBe(time);
  expect(within(feed).getByText("10:20")).toBeVisible();
  expect(within(feed).getByText("11:30")).toBeVisible();
});

test("после сброса перемещает кнопку из начала предыдущего дня перед первым сообщением сегодняшнего", async ({ api }) => {
  const personal = { ...chat, slack_thread_ts: "", context_started_at: "2026-12-03T05:00:00Z" };
  api.respond("GET /chats", [personal]);
  api.respond("GET /chats/c1", personal);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", messagePage([
    { id: "yesterday", author: "U2", content: "Вчерашняя переписка", created_at: "2026-12-04T04:00:00Z", attachments: [] },
    { id: "morning", author: "U2", content: "Сегодняшний утренний вопрос", created_at: "2026-12-04T06:00:00Z", attachments: [] },
  ]));
  api.respond("POST /chats/c1/reset-context", () => {
    const updated = { ...personal, context_started_at: "2026-12-04T05:00:00Z" };
    api.respond("GET /chats/c1", updated);
    return updated;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const marker = await screen.findByRole("group", { name: "Контекст переписки" });
  const yesterday = screen.getByText("Вчерашняя переписка");
  const morning = screen.getByText("Сегодняшний утренний вопрос");
  expect(marker.compareDocumentPosition(yesterday) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await user.click(within(marker).getByRole("button", { name: "Сбросить контекст" }));
  await user.click(screen.getByRole("button", { name: "Начать заново" }));
  await waitFor(() => expect(within(screen.getByRole("group", { name: "Контекст переписки" })).getByRole("status")).toHaveTextContent("Контекст с 04.12.2026"));
  const moved = screen.getByRole("group", { name: "Контекст переписки" });
  expect(yesterday.compareDocumentPosition(moved) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(moved.compareDocumentPosition(morning) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("возврат к списку и повторный выбор сохраняют введённый промпт и черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const prompt = screen.getByRole("textbox", { name: "Промт для ответа" });
  const draft = screen.getByRole("textbox", { name: "Черновик ответа" });
  await user.type(prompt, "Несохранённый промпт");
  await user.clear(draft);
  await user.type(draft, "Несохранённый черновик");
  await user.click(screen.getByRole("button", { name: "К списку чатов" }));
  await user.click(screen.getByRole("button", { name: "Обсуждение" }));
  expect(screen.getByRole("textbox", { name: "Промт для ответа" })).toHaveValue("Несохранённый промпт");
  expect(screen.getByRole("textbox", { name: "Черновик ответа" })).toHaveValue("Несохранённый черновик");
});

test("на телефоне переменные закреплённого редактора открываются поверх чата, в полном экране — под полем", async ({ api }) => {
  vi.stubGlobal("matchMedia", vi.fn().mockImplementation((query: string) => ({
    matches: query === "(max-width: 767px)", media: query,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
  })));
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/prompt/variables", [{ name: "chat.title", description: "Название чата" }]);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await user.click(screen.getByRole("button", { name: "Открыть поле «Промт для ответа»" }));
  await user.click(screen.getByRole("button", { name: "Переменные" }));
  const variable = await screen.findByRole("button", { name: "{{chat.title}}" });
  expect(screen.getByRole("region", { name: "Переписка" }).contains(variable)).toBe(false);
  await user.click(variable);
  expect(screen.getByRole("textbox", { name: "Промт для ответа" })).toHaveValue("{{chat.title}}");
  await user.click(screen.getByRole("button", { name: "Развернуть ленту на весь экран" }));
  await user.click(screen.getByRole("button", { name: "Переменные" }));
  const inlineVariable = await screen.findByRole("button", { name: "{{chat.title}}" });
  expect(screen.getByRole("region", { name: "Переписка" }).contains(inlineVariable)).toBe(true);
});

test("ошибки и файлы находятся в прокручиваемой истории, а не в закреплённых полях", async ({ api }) => {
  vi.stubGlobal("matchMedia", vi.fn((query: string) => ({
    matches: query === "(max-width: 767px)", media: query, onchange: null,
    addListener: vi.fn(), removeListener: vi.fn(), addEventListener: vi.fn(),
    removeEventListener: vi.fn(), dispatchEvent: vi.fn(),
  })));
  const failed = { ...chat, generation_status: "failed", generation_error: "Длинная ошибка. ".repeat(80) };
  api.respond("GET /chats", [failed]);
  api.respond("GET /chats/c1", failed);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", Array.from({ length: 20 }, (_, i) => ({ path: `output/${i}.txt`, name: `${i}.txt` })));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const history = screen.getByRole("region", { name: "История сообщений" });
  expect(within(history).getByRole("alert")).toHaveTextContent("Длинная ошибка");
  const files = within(history).getByText("Файлы ответа (20)");
  expect(files.closest("details")).not.toHaveAttribute("open");
  await user.click(files);
  expect(await within(history).findByRole("link", { name: "19.txt" })).toBeVisible();
  expect(history.contains(screen.getByRole("textbox", { name: "Промт для ответа" }))).toBe(false);
  expect(history.contains(screen.getByRole("textbox", { name: "Черновик ответа" }))).toBe(false);
});


test("повторяет ошибочный запрос из истории без потери нового промпта и черновика", async ({ api }) => {
  const failed = { ...chat, generation_status: "failed", generation_error: "Нет связи" };
  api.respond("GET /chats", [failed]); api.respond("GET /chats/c1", failed);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "failed-request", author: "Я", content: "",
    local_prompt: "Исходный запрос", local_status: "failed", local_error: "Нет связи", attachments: [] }]));
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/generate", { ...chat, generation_status: "queued" });
  let persisted = { ...chat, reply_prompt: "" };
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    const value = body as { draft?: string; prompt?: string };
    persisted = { ...persisted, draft: value.draft ?? persisted.draft, reply_prompt: value.prompt ?? persisted.reply_prompt };
    return persisted;
  });
  api.respond("GET /chats/c1", () => persisted);
  api.respond("POST /chats/c1/generate", () => ({ ...persisted, generation_status: "queued", generation_mode: "discussion" }));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  await user.type(screen.getByRole("textbox", { name: "Промт для ответа" }), "Следующее указание");
  const draft = screen.getByRole("textbox", { name: "Черновик ответа" });
  await user.clear(draft); await user.type(draft, "Сохранить текст");
  await user.click(within(screen.getByRole("region", { name: "История сообщений" })).getByRole("button", { name: "Повторить запрос" }));
  await waitFor(() => expect(api.mutations().filter(request => request.method === "POST")).toEqual([{
    method: "POST", path: "/chats/c1/generate", body: { prompt: "Исходный запрос", mode: "discussion" },
  }]));
  expect(screen.getByRole("textbox", { name: "Промт для ответа" })).toHaveValue("Следующее указание");
  expect(draft).toHaveValue("Сохранить текст");
});


test.for([
  { generation_status: "running", delivery_status: null },
  { generation_status: "idle", delivery_status: "unknown" },
  { generation_status: "idle", delivery_status: "sending" },
])("не повторяет обсуждение при занятой генерации или неясной отправке: $generation_status/$delivery_status", async (state, { api }) => {
  const busyChat = { ...chat, ...state };
  api.respond("GET /chats", [busyChat]); api.respond("GET /chats/c1", busyChat);
  api.respond("GET /chats/c1/messages/page", messagePage([{ id: "failed-request", author: "Я", content: "",
    local_prompt: "Исходный запрос", local_status: "failed", local_error: "Нет связи", attachments: [] }]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(await screen.findByRole("button", { name: "Повторить запрос" })).toBeDisabled();
  expect(api.mutations().filter(request => request.method === "POST")).toEqual([]);
});


test("показывает ожидание лимита в истории и сохраняет запрос без повторного запуска", async ({ api }) => {
  const waiting = { ...chat, generation_status: "awaiting_limit" };
  api.respond("GET /chats", [waiting]); api.respond("GET /chats/c1", waiting);
  api.respond("GET /chats/c1/messages/page", messagePage([])); api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const history = screen.getByRole("region", { name: "История сообщений" });
  expect(within(history).getByRole("status")).toHaveTextContent("Запрос продолжится автоматически");
  expect(api.mutations()).toEqual([]);
});

test("группирует соседние сообщения, сохраняя вложения и реакции каждого", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([
    { id: "m1", author: "U2", author_name: "Анна", content: "Первая строка", created_at: "2026-12-05T10:00:00Z", attachments: [] },
    { id: "m2", author: "U2", author_name: "Анна", content: "Вторая строка", created_at: "2026-12-05T10:00:30Z", attachments: [{ id: "file", name: "report.txt", path: "slack/report.txt", status: "available" }], reactions: [{ name: "thumbsup", count: 2 }] },
    { id: "m3", author: "U3", author_name: "Иван", content: "Ответ", created_at: "2026-12-05T10:00:40Z", attachments: [] },
  ]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: /^Обсуждение$/ }));
  const feed = await screen.findByRole("region", { name: "История сообщений" });
  await within(feed).findByText("Вторая строка");
  expect(within(feed).getAllByText("Анна", { exact: true })).toHaveLength(1);
  expect(within(feed).getByText("Иван", { exact: true })).toBeVisible();
  expect(within(feed).getByRole("link", { name: "report.txt" })).toHaveAttribute("href", "/api/chats/c1/files?path=slack%2Freport.txt");
  expect(within(feed).getByText("👍")).toBeVisible();
});

test("подгружает предыдущую страницу у верха и сохраняет положение и группировку", async ({ api }) => {
  const latest = { id: "m2", author: "U2", author_name: "Анна", content: "Продолжение",
    received_at: "2026-12-05T10:00:30Z", created_at: "2026-12-05T10:00:30Z", attachments: [] };
  const older = { ...latest, id: "m1", content: "Начало", received_at: "2026-12-05T10:00:00Z", created_at: "2026-12-05T10:00:00Z" };
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", { items: [latest], older_cursor: "before", has_more: true });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await screen.findByText("Продолжение");
  expect(screen.queryByText("Начало")).not.toBeInTheDocument();
  const feed = screen.getByRole("region", { name: "История сообщений" });
  Object.defineProperties(feed, {
    scrollHeight: { get: () => screen.queryByText("Начало") ? 2600 : 2000, configurable: true },
    clientHeight: { value: 400, configurable: true },
  });
  feed.scrollTop = 1600;
  fireEvent.scroll(feed);
  feed.scrollTop = 100;
  api.respond("GET /chats/c1/messages/page", { items: [older], older_cursor: null, has_more: false });
  fireEvent.scroll(feed);
  await screen.findByText("Начало");
  expect(feed.scrollTop).toBe(700);
  expect(screen.queryByRole("button", { name: "Новые сообщения — перейти в конец" })).not.toBeInTheDocument();
  expect(within(feed).getAllByText("Анна", { exact: true })).toHaveLength(1);
  expect(within(feed).getAllByRole("separator")).toHaveLength(1);
  expect(api.queriesOf("GET /chats/c1/messages/page").at(-1)).toEqual({ limit: "50", before: "before" });
  expect(screen.queryByRole("button", { name: "Загрузить предыдущие сообщения" })).not.toBeInTheDocument();
});

test.for(["cutoff", "empty", "future", "paged"] as const)("сбрасывает контекст из заголовка при истории %s", async (scenario, { api }) => {
  const personal = { ...chat, slack_thread_ts: "", context_started_at: scenario === "future" ? "2026-12-07T05:00:00Z" : "2026-12-01T05:00:00Z" };
  api.respond("GET /chats", [personal]);
  api.respond("GET /chats/c1", personal);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", {
    ...messagePage(scenario === "empty" ? [] : [{
      id: "recent", author: "U2", content: "Видимая часть истории", attachments: [],
      created_at: "2026-12-06T06:00:00Z", received_at: "2026-12-06T06:00:00Z",
    }]),
    history_days: 15, history_cutoff: "2026-12-05T05:00:00Z",
    older_cursor: scenario === "paged" ? "older-page" : null,
  });
  api.respond("POST /chats/c1/reset-context", () => {
    const updated = { ...personal, context_started_at: "2026-12-06T05:00:00Z" };
    api.respond("GET /chats/c1", updated);
    return updated;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const header = await screen.findByRole("group", { name: "Заголовок переписки" });
  const marker = screen.getByRole("group", { name: "Контекст переписки" });
  expect(within(marker).getByRole("button", { name: "Сбросить контекст" })).toBeEnabled();
  expect(within(header).queryByText(/Контекст с/)).not.toBeInTheDocument();
  const reset = within(header).getByRole("button", { name: "Сбросить контекст" });
  expect(reset).toBeEnabled();
  expect(reset).toHaveAttribute("title", "Сбросить контекст");
  if (scenario === "paged") expect(screen.getByRole("button", { name: "Загрузить предыдущие сообщения" })).toBeEnabled();
  const before = api.queriesOf("GET /chats/c1/messages/page").length;
  await user.click(reset);
  expect(api.mutations()).toEqual([]);
  expect(screen.getByRole("dialog")).toHaveTextContent("История переписки и черновик сохранятся");
  await user.click(screen.getByRole("button", { name: "Начать заново" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "POST", path: "/chats/c1/reset-context", body: undefined }));
  await waitFor(() => expect(api.queriesOf("GET /chats/c1/messages/page").length).toBeGreaterThan(before));
});

test.for(["loading", "error"] as const)("сброс доступен независимо от состояния истории %s", async (state, { api }) => {
  const personal = { ...chat, slack_thread_ts: "" };
  api.respond("GET /chats", [personal]);
  api.respond("GET /chats/c1", personal);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", state === "loading"
    ? () => new Promise<unknown>(() => {})
    : { error: { status: 500, message: "История недоступна" } });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const header = await screen.findByRole("group", { name: "Заголовок переписки" });
  if (state === "error") expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить сообщения");
  const marker = screen.getByRole("group", { name: "Контекст переписки" });
  expect(within(header).getByRole("button", { name: "Сбросить контекст" })).toBeEnabled();
  expect(within(marker).getByRole("button", { name: "Сбросить контекст" })).toBeEnabled();
});

test.for(["queued", "awaiting_limit"] as const)("обе кнопки сброса заблокированы при %s", async (generation_status, { api }) => {
  const active = { ...chat, slack_thread_ts: "", generation_status };
  api.respond("GET /chats", [active]);
  api.respond("GET /chats/c1", active);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const buttons = await screen.findAllByRole("button", { name: "Сбросить контекст" });
  expect(buttons).toHaveLength(2);
  for (const button of buttons) expect(button).toBeDisabled();
});

test("группы чатов сворачиваются независимо", async ({ api }) => {
  localStorage.removeItem("chat-group:Личные");
  localStorage.removeItem("chat-group:Каналы");
  api.respond("GET /chats", [{ ...chat, slack_thread_ts: "123.456" }, { ...chat, id: "dm", title: "Личная переписка", slack_thread_ts: "" }]);
  const { user } = renderWithProviders(<ChatsPage />);
  await screen.findByRole("button", { name: "Обсуждение" });
  const personal = screen.getByRole("region", { name: "Личные" });
  const channels = screen.getByRole("region", { name: "Каналы" });
  await user.click(within(personal).getByRole("button", { expanded: true }));
  expect(within(personal).queryByRole("button", { name: "Личная переписка" })).toBeNull();
  expect(within(channels).getByRole("button", { name: "Обсуждение" })).toBeVisible();
  await user.click(within(personal).getByRole("button", { expanded: false }));
  expect(within(personal).getByRole("button", { name: "Личная переписка" })).toBeVisible();
  localStorage.removeItem("chat-group:Личные");
});

test("список отмечает непрочитанные без автоматического прочтения", async ({ api }) => {
  api.respond("GET /chats", [{ ...chat, unread: true, unread_at: "2026-12-06T14:00:00Z" }]);
  renderWithProviders(<ChatsPage />);
  expect(await screen.findByLabelText("Непрочитанные сообщения")).toBeVisible();
  expect(api.mutations().filter(m => m.path.endsWith("/read"))).toHaveLength(0);
});

test.for([true, false])("снимает только совпадающий снимок устаревшего непрочитанного: %s", async (matches, { api }) => {
  const expiredAt = "2026-11-20T12:00:00Z";
  const unreadAt = matches ? expiredAt : "2026-12-07T12:00:00Z";
  const direct = { ...chat, slack_thread_ts: "", unread: true, unread_at: unreadAt };
  api.respond("GET /chats", [direct]);
  api.respond("GET /chats/c1", direct);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("GET /chats/c1/messages/page", { ...messagePage([]), expired_unread_at: expiredAt });
  api.respond("POST /chats/c1/read", {});
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(300);
  vi.spyOn(Element.prototype, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 390, 300));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await screen.findByText("Сообщений пока нет");
  if (matches) {
    await waitFor(() => expect(api.mutations()).toContainEqual({ method: "POST", path: "/chats/c1/read", body: { at: expiredAt } }));
  } else {
    expect(api.mutations().filter(value => value.path.endsWith("/read"))).toHaveLength(0);
  }
});

test("кнопки очистки независимы, возвращают фокус и сохраняют пустой черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const prompt = screen.getByLabelText("Промт для ответа");
  const draft = screen.getByLabelText("Черновик ответа");
  const clearPrompt = screen.getByRole("button", { name: "Очистить промпт" });
  const clearDraft = screen.getByRole("button", { name: "Очистить черновик ответа" });
  expect(clearPrompt).toBeVisible();
  expect(clearPrompt).toBeDisabled();
  await user.type(prompt, "Очистить только этот промпт");
  await user.click(clearPrompt);
  expect(prompt).toHaveValue("");
  expect(prompt).toHaveFocus();
  expect(draft).toHaveValue("Старый ответ");
  await user.type(prompt, "Оставить промпт");
  await user.click(clearDraft);
  expect(draft).toHaveValue("");
  expect(draft).toHaveFocus();
  expect(prompt).toHaveValue("Оставить промпт");
  expect(clearDraft).toBeDisabled();
  expect(api.mutations()).toEqual([]);
  api.respond("GET /chats/c1", { ...chat, draft: "" });
  api.respond("PUT /chats/c1/draft", { ...chat, draft: "" });
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await waitFor(() => expect(api.mutations()).toEqual([
    { method: "PUT", path: "/chats/c1/draft", body: { draft: "", prompt: "Оставить промпт", expected_draft: "Старый ответ", expected_prompt: "" } },
  ]));
});


test("очистка сообщения собеседника сохраняет промпт и черновик", async ({ api }) => {
  const local = { ...chat, slack_team_id: null };
  api.respond("GET /chats", [local]);
  api.respond("GET /chats/c1", local);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const incoming = screen.getByLabelText("Сообщение собеседника");
  const prompt = screen.getByLabelText("Промт для ответа");
  const clear = screen.getByRole("button", { name: "Очистить сообщение собеседника" });
  expect(clear).toBeVisible();
  expect(clear).toBeDisabled();
  await user.type(incoming, "Проверяемое сообщение");
  await user.type(prompt, "Сохранить этот промпт");
  await user.click(clear);
  expect(incoming).toHaveValue("");
  expect(incoming).toHaveFocus();
  expect(prompt).toHaveValue("Сохранить этот промпт");
  expect(screen.getByLabelText("Черновик ответа")).toHaveValue("Старый ответ");
  expect(clear).toBeDisabled();
  expect(api.mutations()).toEqual([]);
});

test("аккаунт и лимиты остаются видимы в полноэкранной переписке", async ({ api }) => {
  const selected = { ...chat, llm_account_id: "a1" };
  api.respond("GET /chats", [selected]);
  api.respond("GET /chats/c1", selected);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /llm-accounts", [{ id: "a1", label: "Codex — основной", provider: "openai", default_model: "gpt-6.1-sol", reports_usage: true, usage_5h_pct: "26", usage_week_pct: "64" }]);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await user.click(await screen.findByRole("button", { name: "Развернуть ленту на весь экран" }));
  const conversation = screen.getByRole("region", { name: "Переписка" });
  expect(await within(conversation).findByLabelText("Текущий LLM-аккаунт")).toHaveTextContent("5 ч 26% · нед. 64%");
});


test("переключение между двумя чатами автоматически сохраняет оба редактора", async ({ api }) => {
  const other = { ...chat, id: "c2", title: "Второй чат", draft: "Ответ второго" };
  api.respond("GET /chats", [chat, other]);
  api.respond("GET /chats/c1", chat); api.respond("GET /chats/c2", other);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c2/messages/page", messagePage([]));
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    const value = body as { draft?: string; prompt?: string };
    const saved = { ...chat, draft: value.draft ?? chat.draft, reply_prompt: value.prompt ?? "" };
    api.respond("GET /chats/c1", saved); return saved;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  fireEvent.change(screen.getByLabelText("Черновик ответа"), { target: { value: "Ответ первого" } });
  fireEvent.change(screen.getByLabelText("Промт для ответа"), { target: { value: "Промпт первого" } });
  await user.click(screen.getByRole("button", { name: "Второй чат" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({
    method: "PUT", path: "/chats/c1/draft", body: { draft: "Ответ первого", prompt: "Промпт первого", expected_draft: "Старый ответ", expected_prompt: "" },
  }));
  await user.click(screen.getByRole("button", { name: "Обсуждение" }));
  expect(screen.getByLabelText("Черновик ответа")).toHaveValue("Ответ первого");
  expect(screen.getByLabelText("Промт для ответа")).toHaveValue("Промпт первого");
});


test.for(["prompt", "draft"])("Enter отправляет нужное поле, Ctrl+Enter переносит строку: %s", async (target, { api }) => {
  let persisted = { ...chat, reply_prompt: "" };
  api.respond("GET /chats", [chat]); api.respond("GET /chats/c1", () => persisted);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    const value = body as { draft?: string; prompt?: string };
    persisted = { ...persisted, draft: value.draft ?? persisted.draft, reply_prompt: value.prompt ?? persisted.reply_prompt };
    return persisted;
  });
  api.respond("POST /chats/c1/generate", () => ({ ...persisted, generation_status: "queued", generation_mode: "discussion" }));
  api.respond("POST /chats/c1/send", () => { persisted = { ...persisted, draft: "" }; return { id: "sent", author: "Я", content: "A\nD" }; });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" })); await openFields(user);
  const field = screen.getByLabelText(target === "prompt" ? "Промт для ответа" : "Черновик ответа") as HTMLTextAreaElement;
  fireEvent.change(field, { target: { value: "ABCD" } }); await user.click(field); field.setSelectionRange(1, 3);
  await user.keyboard("{Control>}{Enter}{/Control}");
  expect(field).toHaveValue("A\nD"); expect(field.selectionStart).toBe(2);
  expect(api.mutations().filter(request => request.method === "POST")).toEqual([]);
  fireEvent.keyDown(field, { key: "Enter", isComposing: true });
  fireEvent.keyDown(field, { key: "Enter", repeat: true });
  expect(api.mutations().filter(request => request.method === "POST")).toEqual([]);
  await user.keyboard("{Enter}");
  await waitFor(() => expect(api.mutations().filter(request => request.method === "POST")).toEqual([
    target === "prompt" ? { method: "POST", path: "/chats/c1/generate", body: { prompt: "A\nD", mode: "discussion" } }
      : { method: "POST", path: "/chats/c1/send", body: undefined },
  ]));
});


test.for(["empty", "generating", "uncertain"])("Enter не отправляет пустые или заблокированные поля: %s", async (state, { api }) => {
  const blocked = { ...chat, draft: state === "empty" ? "" : chat.draft,
    reply_prompt: state === "empty" ? "   " : "Промпт",
    generation_status: state === "generating" ? "running" : "idle",
    delivery_status: state === "uncertain" ? "unknown" : null };
  api.respond("GET /chats", [blocked]); api.respond("GET /chats/c1", blocked);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" })); await openFields(user);
  for (const label of ["Промт для ответа", "Черновик ответа"]) {
    fireEvent.keyDown(screen.getByLabelText(label), { key: "Enter" });
  }
  expect(api.mutations().filter(request => request.method === "POST")).toEqual([]);
});


test("подпись автосохранения рядом со временем появляется только после записи непустого текста", async ({ api }) => {
  let persisted = { ...chat, draft: "", reply_prompt: "", last_message_at: "2026-12-07T12:15:00Z" };
  api.respond("GET /chats", [persisted]); api.respond("GET /chats/c1", () => persisted);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  let release: ((value: typeof persisted) => void) | undefined;
  api.respond("PUT /chats/c1/draft", () => new Promise(resolve => { release = resolve; }));
  const { user } = renderWithProviders(<ChatsPage />);
  const row = await screen.findByRole("button", { name: "Обсуждение" });
  expect(within(row).queryByText("Автосохранение")).toBeNull();
  await user.click(row); await openFields(user);
  const draft = screen.getByLabelText("Черновик ответа");
  fireEvent.change(draft, { target: { value: "Сохранить текст" } });
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await waitFor(() => expect(release).toBeDefined());
  expect(within(row).queryByText("Автосохранение")).toBeNull();
  persisted = { ...persisted, draft: "Сохранить текст" }; release!(persisted);
  const label = await within(row).findByText("Автосохранение");
  expect(label.parentElement?.querySelector("time")).not.toBeNull();
  expect(row).toHaveAttribute("aria-label", "Обсуждение");
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    const value = body as { draft?: string; prompt?: string };
    persisted = { ...persisted, draft: value.draft ?? persisted.draft, reply_prompt: value.prompt ?? persisted.reply_prompt };
    return persisted;
  });
  fireEvent.change(draft, { target: { value: "   " } });
  expect(within(row).queryByText("Автосохранение")).toBeNull();
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await screen.findByText("Сохранено", { exact: true });
  expect(within(row).queryByText("Автосохранение")).toBeNull();
  fireEvent.change(screen.getByLabelText("Промт для ответа"), { target: { value: "Один непустой промпт" } });
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  expect(await within(row).findByText("Автосохранение")).toBeVisible();
  api.respond("PUT /chats/c1/draft", { error: { status: 503, message: "Нет связи" } });
  fireEvent.change(draft, { target: { value: "Ещё не сохранено" } });
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await screen.findByRole("button", { name: "Повторить сохранение" });
  expect(within(row).queryByText("Автосохранение")).toBeNull();
});


test.for(["prompt", "draft"] as const)("поздний ответ сохраняет новый %s после переключения чатов", async (field, { api }) => {
  let server = { ...chat, draft: "Первый ответ", reply_prompt: "Первый промпт", slack_team_id: null };
  const second = { ...server, id: "c2", title: "Второй чат" };
  api.respond("GET /chats", [server, second]);
  api.respond("GET /chats/c1", () => server);
  api.respond("GET /chats/c2", second);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c2/messages/page", messagePage([]));
  let release!: (value: unknown) => void;
  api.respond(field === "prompt" ? "POST /chats/c1/generate" : "POST /chats/c1/send", () => new Promise(resolve => { release = resolve; }));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const action = field === "prompt" ? "Обсудить в чате" : "Отправить";
  await user.click(screen.getByRole("button", { name: action }));
  await waitFor(() => expect(release).toBeDefined());
  await user.click(screen.getByRole("button", { name: "Второй чат" }));
  await user.click(screen.getByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(screen.getByRole("button", { name: action })).toBeDisabled();
  const label = field === "prompt" ? "Промт для ответа" : "Черновик ответа";
  fireEvent.change(screen.getByLabelText(label), { target: { value: "Новый текст" } });
  if (field === "draft") server = { ...server, draft: "" };
  release(field === "prompt" ? server : { id: "sent", content: "Первый ответ" });
  await waitFor(() => expect(screen.getByRole("button", { name: action })).not.toBeDisabled());
  expect(screen.getByLabelText(label)).toHaveValue("Новый текст");
  expect(JSON.parse(localStorage.getItem("tracker.chat-composer:u1:c1")!)).toMatchObject({ [field]: "Новый текст" });
});


test.for(["draft", "prompt"] as const)("выбор версии защищает %s после возврата в чат", async (field, { api }) => {
  const key = "tracker.chat-composer:u1:c1";
  localStorage.setItem(key, JSON.stringify({ draft: "Локальная копия", expected_draft: "Устаревший" }));
  const server = { ...chat, reply_prompt: "Серверный промпт" };
  const second = { ...server, id: "c2", title: "Второй чат" };
  api.respond("GET /chats", [server, second]);
  api.respond("GET /chats/c1", server);
  api.respond("GET /chats/c2", second);
  api.respond("GET /chats/c1/messages/page", messagePage([]));
  api.respond("GET /chats/c2/messages/page", messagePage([]));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await screen.findByRole("button", { name: "Использовать серверный текст" });
  let release!: (value: unknown) => void;
  api.respond("GET /chats/c1", () => new Promise(resolve => { release = resolve; }));
  await user.click(screen.getByRole("button", { name: "Использовать серверный текст" }));
  await waitFor(() => expect(release).toBeDefined());
  const resolveChoice = release;
  api.respond("GET /chats/c1", server);
  await user.click(screen.getByRole("button", { name: "Второй чат" }));
  await user.click(screen.getByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(screen.getByRole("button", { name: "Использовать серверный текст" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Сохранить мой вариант" })).toBeDisabled();
  const input = screen.getByLabelText(field === "draft" ? "Черновик ответа" : "Промт для ответа");
  expect(input).toBeDisabled();
  // Дополнительно проверяем защиту редакции при программной правке во время запроса.
  fireEvent.change(input, { target: { value: "Новый текст" } });
  resolveChoice(server);
  await waitFor(() => expect(input).not.toBeDisabled());
  expect(input).toHaveValue("Новый текст");
  expect(JSON.parse(localStorage.getItem(key)!)).toMatchObject({ [field]: "Новый текст" });
});


test.for(["queued", "running", "awaiting_limit"])("останавливает конкретный запуск чата: %s", async (state, { api }) => {
  let current = { ...chat, generation_id: "g1", generation_status: state };
  api.respond("GET /chats", [current]);
  api.respond("GET /chats/c1", () => current);
  api.respond("POST /chats/c1/stop", () => {
    current = { ...current, generation_status: "stopping" };
    return current;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const header = screen.getByRole("group", { name: "Заголовок переписки" });
  const stop = within(header).getByRole("button", { name: "Остановить генерацию" });
  await user.click(stop);
  expect(api.mutations().filter(item => item.path.endsWith("/stop"))).toEqual([]);
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Остановить" }));
  const stopping = await within(header).findByRole("button", { name: "Останавливаем генерацию" });
  expect(stopping).toBeDisabled();
  await user.click(stopping);
  expect(api.mutations().filter(item => item.path.endsWith("/stop"))).toEqual([
    { method: "POST", path: "/chats/c1/stop", body: { generation_id: "g1" } },
  ]);
  expect(api.mutations().some(item => item.path.endsWith("/send"))).toBe(false);
});

test("остановка доступна в полноэкранном чате и скрыта после завершения", async ({ api }) => {
  api.respond("GET /chats", [{ ...chat, generation_status: "running", generation_id: "g1" }]);
  api.respond("GET /chats/c1", { ...chat, generation_status: "running", generation_id: "g1" });
  api.respond("POST /chats/c1/stop", () => {
    const stopped = { ...chat, generation_status: "stopped", generation_id: "g1" };
    api.respond("GET /chats/c1", stopped);
    return stopped;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await user.click(screen.getByRole("button", { name: "Развернуть ленту на весь экран" }));
  await user.click(screen.getByRole("button", { name: "Остановить генерацию" }));
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Остановить" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Остановить генерацию" })).not.toBeInTheDocument());
  expect(await screen.findByText("Генерация остановлена пользователем")).toBeVisible();
});


test("отмена подтверждения сохраняет работающую генерацию", async ({ api }) => {
  const running = { ...chat, generation_id: "g1", generation_status: "running" };
  api.respond("GET /chats", [running]); api.respond("GET /chats/c1", running);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await user.click(screen.getByRole("button", { name: "Остановить генерацию" }));
  expect(screen.getByRole("dialog")).toHaveTextContent("Остановить генерацию ответа?");
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Отмена" }));
  expect(screen.getByRole("button", { name: "Остановить генерацию" })).toBeEnabled();
  expect(api.mutations().filter(item => item.path.endsWith("/stop"))).toEqual([]);
});


test.for(["queued", "running", "awaiting_limit"])("редактирует поля и отправляет дополнение в текущий поток: %s", async (status, { api }) => {
  let current = { ...chat, reply_prompt: "Дополнение", generation_id: "g1", generation_status: status };
  api.respond("GET /chats", [current]);
  api.respond("GET /chats/c1", () => current);
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    current = { ...current, ...(body as object) }; return current;
  });
  let release!: () => void;
  api.respond("POST /chats/c1/followups", () => new Promise(resolve => { release = () => resolve(current); }));
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const prompt = screen.getByLabelText("Промт для ответа");
  const draft = screen.getByLabelText("Черновик ответа");
  expect(prompt).toBeEnabled(); expect(draft).toBeEnabled();
  expect(screen.getByRole("button", { name: "Сформировать ответ" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Отправить в Slack" })).toBeDisabled();
  await user.clear(draft); await user.type(draft, "Моя правка");
  await user.click(prompt); await user.keyboard("{Enter}");
  await waitFor(() => expect(release).toBeDefined());
  expect(api.mutations()).toContainEqual({ method: "POST", path: "/chats/c1/followups", body: { prompt: "Дополнение", generation_id: "g1" } });
  expect(prompt).toBeEnabled(); expect(draft).toBeEnabled();
  await user.type(prompt, " Следующее сообщение");
  release();
  await waitFor(() => expect(screen.getByRole("button", { name: "Обсудить в чате" })).toBeEnabled());
  expect(prompt).toHaveValue("Дополнение Следующее сообщение");
  expect(draft).toHaveValue("Моя правка");
  expect(api.mutations().some(item => /\/(generate|send)$/.test(item.path))).toBe(false);
});

test("остановка блокирует отправку в модель, но позволяет редактировать поля", async ({ api }) => {
  const current = { ...chat, reply_prompt: "Ещё", generation_id: "g1", generation_status: "stopping" };
  api.respond("GET /chats", [current]); api.respond("GET /chats/c1", current);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  expect(screen.getByLabelText("Промт для ответа")).toBeEnabled();
  expect(screen.getByLabelText("Черновик ответа")).toBeEnabled();
  expect(screen.getByRole("button", { name: "Обсудить в чате" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Сформировать ответ" })).toBeDisabled();
});


test("заполняет очищенный во время генерации черновик именно ответом модели", async ({ api }) => {
  const running = { ...chat, generation_id: "g1", generation_status: "running" };
  api.respond("GET /chats", [running]); api.respond("GET /chats/c1", running);
  api.respond("GET /chats/c1/generations/g1/result", { content: "Результат модели", draft: "Старая сохранённая правка" });
  function CompleteGeneration() {
    const client = useQueryClient();
    return <button onClick={() => client.setQueryData(["chat", "c1"], { ...running, generation_status:"idle", draft:"Старая сохранённая правка" })}>Завершить тестовую генерацию</button>;
  }
  const { user } = renderWithProviders(<><ChatsPage /><CompleteGeneration /></>);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  await openFields(user);
  const draft = screen.getByLabelText("Черновик ответа"); await user.clear(draft);
  api.respond("GET /chats/c1", { ...running, generation_status: "idle", draft: "Старая сохранённая правка" });
  await user.click(screen.getByRole("button", { name: "Завершить тестовую генерацию" }));
  await waitFor(() => expect(draft).toHaveValue("Результат модели"));
});
