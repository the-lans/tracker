import { afterEach, beforeEach, expect, vi } from "vitest";
import { QueryClient } from "@tanstack/react-query";
import { test } from "@/test/fixtures";
import { chatComposer } from "./chatComposer";
import { api as clientApi, ApiError } from "./apiClient";
import { advanceSession } from "@/stores/authContext";

beforeEach(() => { localStorage.clear(); vi.useFakeTimers(); });
afterEach(() => vi.useRealTimers());
const key = "tracker.chat-composer:u1:c1";
const values = { draft: "Серверный ответ", reply_prompt: "Серверный промпт" };
const make = (client = new QueryClient(), userId = "u1", chatId = "c1") => {
  client.setQueryData(["chat", chatId], values);
  const store = chatComposer(client, userId, chatId);
  store.sync(values);
  return { store, client };
};

test("сохраняет оба поля на сервер и восстанавливает после смены страницы", async ({ api }) => {
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    const changes = body as { draft: string; prompt: string };
    return { draft: changes.draft, reply_prompt: changes.prompt };
  });
  const { store } = make();
  store.setDraft("Ответ А"); store.setPrompt("Промпт А");
  expect(JSON.parse(localStorage.getItem(key)!)).toEqual({ draft: "Ответ А", prompt: "Промпт А", expected_draft: values.draft, expected_prompt: values.reply_prompt });
  // Новая страница до ответа сети читает локальную копию вместо старых данных GET.
  const restored = make().store;
  expect(restored.snapshot()).toMatchObject({ draft: "Ответ А", prompt: "Промпт А" });
  await store.flush(); await restored.flush();
  expect(api.mutations()).toContainEqual({ method: "PUT", path: "/chats/c1/draft", body: { draft: "Ответ А", prompt: "Промпт А", expected_draft: values.draft, expected_prompt: values.reply_prompt } });
  expect(localStorage.getItem(key)).toBeNull();
});

test("сериализует медленные записи и не затирает более новый ввод ответом сервера", async ({ api }) => {
  let release!: (value: unknown) => void;
  let calls = 0;
  api.respond("PUT /chats/c1/draft", (body: unknown) => {
    if (++calls === 1) return new Promise(resolve => { release = resolve; });
    const changes = body as { draft: string; prompt: string };
    return { draft: changes.draft, reply_prompt: changes.prompt };
  });
  const { store, client } = make();
  store.setDraft("Первый"); store.setPrompt("Первый промпт");
  const saving = store.flush();
  store.setDraft("Последний"); store.setPrompt("Последний промпт");
  expect(api.mutations()).toHaveLength(1);
  release({ draft: "Первый", reply_prompt: "Первый промпт" });
  await saving;
  expect(api.mutations()).toHaveLength(2);
  expect(store.snapshot()).toMatchObject({ draft: "Последний", prompt: "Последний промпт", dirtyDraft: false, dirtyPrompt: false });
  expect(client.getQueryData(["chat", "c1"])).toMatchObject({ draft: "Последний", reply_prompt: "Последний промпт" });
});

test("ошибка сети сохраняет локальную копию и позволяет повторить запись", async ({ api }) => {
  api.respond("PUT /chats/c1/draft", { error: { status: 503, message: "Нет связи" } });
  const { store } = make();
  store.setDraft("Не терять"); store.setPrompt("И промпт тоже");
  await expect(store.flush()).rejects.toThrow();
  expect(store.snapshot()).toMatchObject({ error: true, draft: "Не терять", prompt: "И промпт тоже", localCopy: true });
  store.sync(values);
  expect(store.snapshot().draft).toBe("Не терять");
  api.respond("PUT /chats/c1/draft", { draft: "Не терять", reply_prompt: "И промпт тоже" });
  await store.flush();
  expect(store.snapshot()).toMatchObject({ error: false, dirtyDraft: false, dirtyPrompt: false });
});

test("пустые правки, другие чаты и пользователи хранятся независимо", async ({ api }) => {
  const client = new QueryClient();
  const { store } = make(client);
  store.setDraft(""); store.setPrompt("");
  expect(chatComposer(client, "u1", "c1")).toBe(store);
  expect(make(client, "u1", "c2").store.snapshot().draft).toBe(values.draft);
  expect(make(client, "u2", "c1").store.snapshot().draft).toBe(values.draft);
  expect(make().store.snapshot()).toMatchObject({ draft: "", prompt: "" });
  api.respond("PUT /chats/c1/draft", { draft: "", reply_prompt: "" });
  await store.flush();
});

test("не отправляет отложенную запись после смены авторизации", async ({ api }) => {
  const { store } = make(); store.setDraft("Личный текст");
  advanceSession();
  await expect(store.flush()).rejects.toThrow("Сессия изменена");
  expect(api.mutations()).toHaveLength(0);
});

test("автосохранение срабатывает после паузы ввода", async ({ api }) => {
  vi.useFakeTimers();
  try {
    const { store } = make();
    store.setPrompt("Без кнопки сохранения");
    expect(api.mutations()).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(650);
    expect(api.mutations()).toContainEqual({ method: "PUT", path: "/chats/c1/draft", body: { prompt: "Без кнопки сохранения", expected_prompt: values.reply_prompt } });
    await store.flush();
  } finally { vi.useRealTimers(); }
});


test("устаревшая локальная копия не перезаписывает новый серверный текст", async ({ api }) => {
  localStorage.setItem(key, JSON.stringify({ draft: "Локальный", expected_draft: "Старый" }));
  const { store } = make();
  await vi.advanceTimersByTimeAsync(650);
  expect(api.mutations()).toHaveLength(0);
  expect(store.snapshot()).toMatchObject({ draft: "Локальный", conflict: { draft: values.draft } });
  api.respond("GET /chats/c1", values);
  await store.resolveConflict("local");
  expect(api.mutations()).toContainEqual({ method: "PUT", path: "/chats/c1/draft", body: { draft: "Локальный", expected_draft: values.draft } });
});

test("копия без исходного снимка требует явного выбора", async ({ api }) => {
  localStorage.setItem(key, JSON.stringify({ prompt: "Старая копия" }));
  const { store } = make();
  await expect(store.flush()).rejects.toThrow("Сравните");
  expect(api.mutations()).toHaveLength(0);
  api.respond("GET /chats/c1", values);
  await store.resolveConflict("server");
  expect(store.snapshot()).toMatchObject({ prompt: values.reply_prompt, conflict: null, dirtyPrompt: false });
  expect(localStorage.getItem(key)).toBeNull();
});

test("запоздалые ответы не очищают новый ввод после повторного открытия чата", async () => {
  const { store, client } = make();
  let finish!: () => void;
  const action = store.runAction(async revision => {
    await new Promise<void>(resolve => { finish = resolve; });
    store.clearPrompt(revision.prompt, values.reply_prompt);
    store.acceptDraft("", revision.draft);
  });
  const reopened = chatComposer(client, "u1", "c1");
  expect(reopened.snapshot().actionPending).toBe(true);
  reopened.setPrompt("Новый промпт"); reopened.setDraft("Новый ответ");
  finish(); await action;
  expect(reopened.snapshot()).toMatchObject({ prompt: "Новый промпт", draft: "Новый ответ", dirtyDraft: true, dirtyPrompt: true, actionPending: false });
  expect(JSON.parse(localStorage.getItem(key)!)).toMatchObject({ prompt: "Новый промпт", draft: "Новый ответ", expected_draft: "" });
});


test("конфликт во время записи сохраняет обе версии и блокирует повтор без выбора", async ({ api }) => {
  const { store } = make();
  store.setDraft("Мой ответ");
  const put = vi.spyOn(clientApi, "put").mockRejectedValueOnce(new ApiError(409, {
    error: { code: "chat_composer_conflict", message: "Конфликт", request_id: "test" },
  }));
  api.respond("GET /chats/c1", { ...values, draft: "Ответ другой вкладки" });
  try {
    await expect(store.flush()).rejects.toThrow("Конфликт");
    expect(store.snapshot()).toMatchObject({ draft: "Мой ответ", conflict: { draft: "Ответ другой вкладки" }, localCopy: true });
    await expect(store.flush()).rejects.toThrow("Сравните");
    expect(put).toHaveBeenCalledTimes(1);
  } finally { put.mockRestore(); }
});


test.for(["draft", "prompt"] as const)("выбор серверной версии сохраняет новый %s", async (field, { api }) => {
  localStorage.setItem(key, JSON.stringify({ draft: "Локальная копия", expected_draft: "Устаревший" }));
  const { store, client } = make();
  let release!: (value: unknown) => void;
  api.respond("GET /chats/c1", () => new Promise(resolve => { release = resolve; }));
  const resolving = store.resolveConflict("server");
  const reopened = chatComposer(client, "u1", "c1");
  expect(reopened.snapshot().actionPending).toBe(true);
  await expect(reopened.resolveConflict("local")).rejects.toThrow("Дождитесь");
  if (field === "draft") reopened.setDraft("Новый текст");
  else reopened.setPrompt("Новый текст");
  await vi.advanceTimersByTimeAsync(650);
  expect(api.mutations()).toHaveLength(0);
  release(values); await resolving;
  expect(reopened.snapshot()).toMatchObject({ [field]: "Новый текст", actionPending: false, conflict: null });
  expect(JSON.parse(localStorage.getItem(key)!)).toMatchObject({
    [field]: "Новый текст", [field === "draft" ? "expected_draft" : "expected_prompt"]: field === "draft" ? values.draft : values.reply_prompt,
  });
  api.respond("PUT /chats/c1/draft", { ...values, [field === "draft" ? "draft" : "reply_prompt"]: "Новый текст" });
  await reopened.flush();
  expect(localStorage.getItem(key)).toBeNull();
});

test("ошибка выбора версии снимает блокировку и сохраняет локальный текст", async ({ api }) => {
  localStorage.setItem(key, JSON.stringify({ draft: "Локальная копия", expected_draft: "Устаревший" }));
  const { store } = make();
  api.respond("GET /chats/c1", { error: { status: 503, message: "Нет связи" } });
  await expect(store.resolveConflict("server")).rejects.toThrow();
  expect(store.snapshot()).toMatchObject({ actionPending: false, draft: "Локальная копия", dirtyDraft: true });
  expect(store.snapshot().conflict).not.toBeNull();
  expect(JSON.parse(localStorage.getItem(key)!)).toMatchObject({ draft: "Локальная копия" });
});


test.for(["", "  \n "])("заполняет очищенный черновик результатом модели: %j", async (empty) => {
  const { store } = make();
  store.setDraft("Правка до очистки"); store.setDraft(empty);
  await store.acceptGeneratedDraft("Новый ответ модели");
  expect(store.snapshot()).toMatchObject({ draft: "Новый ответ модели", dirtyDraft: false, conflict: null });
});

test("не заменяет непустую правку результатом генерации", async () => {
  const { store } = make(); store.setDraft("Мой текст");
  await store.acceptGeneratedDraft("Результат модели");
  expect(store.snapshot()).toMatchObject({ draft: "Мой текст", dirtyDraft: true });
});

test("ожидает медленную запись очистки и сохраняет следующий ввод", async ({ api }) => {
  let release!: () => void;
  api.respond("PUT /chats/c1/draft", () => new Promise(resolve => { release = () => resolve({draft:"",reply_prompt:values.reply_prompt}); }));
  const { store } = make(); store.setDraft("");
  const save = store.flush();
  const accept = store.acceptGeneratedDraft("Результат модели");
  store.setDraft("Новая правка");
  api.respond("PUT /chats/c1/draft", { draft:"Новая правка",reply_prompt:values.reply_prompt });
  release(); await save; await accept;
  expect(store.snapshot().draft).toBe("Новая правка");
});


test("сохраняет результат в очищенное поле, если на сервере оставалась предыдущая правка", async ({ api }) => {
  const { store } = make(); store.setDraft("");
  api.respond("PUT /chats/c1/draft", { draft:"Ответ модели", reply_prompt:values.reply_prompt });
  await store.acceptGeneratedDraft("Ответ модели", "Предыдущая сохранённая правка");
  expect(store.snapshot()).toMatchObject({ draft:"Ответ модели", dirtyDraft:true });
  await store.flush();
  expect(api.mutations()).toContainEqual({ method:"PUT", path:"/chats/c1/draft", body:{ draft:"Ответ модели", expected_draft:"Предыдущая сохранённая правка" } });
  expect(store.snapshot()).toMatchObject({ draft:"Ответ модели", dirtyDraft:false });
});
