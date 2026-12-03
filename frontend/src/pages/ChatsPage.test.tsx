import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect, vi } from "vitest";
import { ChatsPage } from "@/pages/ChatsPage";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const chat = {
  id: "c1", title: "Обсуждение", draft: "Старый ответ", slack_team_id: "T1",
  generation_status: "idle", generation_error: null, generation_next_attempt_at: null,
  delivery_status: null, delivery_error: null, repository_versions: [],
};

test("показывает историю, недоступное вложение и сохраняет черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", [{ path: "output/result.txt", name: "result.txt" }]);
  api.respond("GET /chats/c1/messages", [{ id: "m1", author: "U2", content: "Вопрос",
    attachments: [{ id: "f1", name: "a.txt", status: "expired", error: "Срок хранения файла истёк" }] }]);
  api.respond("PUT /chats/c1/draft", { ...chat, draft: "Новый ответ" });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(await screen.findByText(/Срок хранения файла истёк/)).toBeVisible();
  expect(screen.getByRole("link", { name: "result.txt" })).toHaveAttribute("href", "/api/chats/c1/files?path=output%2Fresult.txt");
  const draft = screen.getByLabelText("Черновик ответа");
  await user.clear(draft);
  await user.type(draft, "Новый ответ");
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "PUT", path: "/chats/c1/draft", body: { draft: "Новый ответ" } }));
});

test("не позволяет повторить отправку с неизвестным результатом", async ({ api }) => {
  const uncertain = { ...chat, delivery_status: "unknown" };
  api.respond("GET /chats", [uncertain]);
  api.respond("GET /chats/c1", uncertain);
  api.respond("GET /chats/c1/messages", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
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
  api.respond("GET /chats/channel/messages", []);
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
  api.respond("GET /chats/c1/messages", [
    { id: "m1", author: "U2", author_name: "Анна Иванова", author_avatar_url: "https://avatars.slack-edge.com/a.png", content: "Привет", attachments: [] },
    { id: "m2", author: "U3", author_name: null, author_avatar_url: null, content: "Вопрос", attachments: [] },
  ]);
  const { user, container } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(await screen.findByText("Анна Иванова")).toBeVisible();
  expect(screen.queryByText("U2")).not.toBeInTheDocument();
  expect(screen.getByText("U3", { selector: "span" })).toBeVisible();
  expect(container.querySelector('img[src="https://avatars.slack-edge.com/a.png"]')).toBeInTheDocument();
});

test("генерирует ответ без промпта и блокирует повторный запуск", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages", [{ id: "m1", author: "U2", content: "Когда релиз?", attachments: [] }]);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/generate", () => {
    const queued = { ...chat, generation_status: "queued" };
    api.respond("GET /chats/c1", queued);
    return queued;
  });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  const generate = await screen.findByRole("button", { name: "Сформировать ответ" });
  expect(generate).toBeEnabled();
  await user.click(generate);
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "POST", path: "/chats/c1/generate", body: { prompt: "" } }));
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
  api.respond("GET /chats/c1/messages", [{ id: "m1", author: "U2", content: "Вложения", attachments: [
    { id: "f1", name: "макет.png", path: "slack/F1.png", status: "available" },
    { id: "f2", name: "документ.pdf", path: "slack/F2.pdf", status: "available" },
    { id: "f3", name: "старый.png", path: "slack/F3.png", status: "expired", error: "Срок хранения файла истёк" },
    { id: "f4", name: "схема.svg", path: "slack/F4.svg", status: "available" },
  ] }]);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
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
  api.respond("GET /chats/c1/messages", [first]);
  api.respond("GET /chats/c1/outputs", []);
  api.respond("POST /chats/c1/send", next);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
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
  api.respond("GET /chats/c1/messages", [first, next]);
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
  api.respond("GET /chats/c1/messages", [{ id: "m1", author: "U2", content: "Контекст переписки", attachments: [] }]);
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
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
  api.respond("GET /chats/c1/messages", []);
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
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
  api.respond("GET /chats/c1/messages", [
    { id: "m1", author: "U2", content: "Сообщение с реакцией", attachments: [], reactions: [{ name: "thumbsup", count: 7 }] },
    { id: "m2", author: "U3", content: "Удалено", attachments: [], deleted: true, reactions: [{ name: "heart", count: 1 }] },
  ]);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(await screen.findByLabelText("thumbsup: 7")).toBeVisible();
  expect(screen.queryByLabelText("heart: 1")).not.toBeInTheDocument();
  expect(api.mutations()).toEqual([]);
});

test("ручка учитывает удержание конца переписки, а не только полноэкранный режим", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/messages", []);
  api.respond("GET /chats/c1/outputs", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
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
