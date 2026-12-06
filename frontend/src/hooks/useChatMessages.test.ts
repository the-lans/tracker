import { act, waitFor } from "@testing-library/react";
import { expect, vi } from "vitest";
import { test } from "@/test/fixtures";
import { renderHookWithClient } from "@/test/renderWithProviders";
import { useChatMessages } from "@/hooks/useChatMessages";

const route = "GET /chats/c1/messages/page";
const message = (n: number) => ({ id: String(n).padStart(4, "0"), received_at: "2026-12-05T10:00:00+00:00", content: `Сообщение ${n}` });

test("открывает хвост, подгружает историю и обновляет ответ без повторов", async ({ api }) => {
  const tail = Array.from({ length: 50 }, (_, i) => message(i + 50));
  api.respond(route, { items: tail, older_cursor: "older", has_more: true });
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<ReturnType<typeof message>>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  expect(api.queriesOf(route)).toEqual([{ limit: "50" }]);
  api.respond(route, { items: Array.from({ length: 50 }, (_, i) => message(i)), older_cursor: null, has_more: false });
  act(() => result.current.loadOlder());
  await waitFor(() => expect(result.current.data).toHaveLength(100));
  expect(result.current.hasOlder).toBe(false);
  expect(api.queriesOf(route).at(-1)).toEqual({ limit: "50", before: "older" });
  api.respond(route, { items: [{ ...message(99), content: "Завершённый ответ" }, message(100)], older_cursor: null, has_more: false });
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(101));
  expect(result.current.data?.find((x) => x.id === "0099")?.content).toBe("Завершённый ответ");
  expect(result.current.data?.[0].id).toBe("0000");
  expect(api.queriesOf(route).at(-1)).toMatchObject({ limit: "100", after: `${tail[0].received_at}|0050` });
});

test("догружает всплеск новых сообщений без разрывов между опросами", async ({ api }) => {
  const all = Array.from({ length: 251 }, (_, i) => message(i));
  let first = true;
  api.respond(route, () => {
    if (first) {
      first = false;
      return { items: [all[0]], older_cursor: null, has_more: false };
    }
    const after = api.queriesOf(route).at(-1)?.after ?? "";
    const index = Number(after.split("|")[1]);
    const items = all.slice(index, index + 100);
    return { items, older_cursor: null, has_more: index + 100 < all.length };
  });
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<ReturnType<typeof message>>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(251));
  expect(result.current.data?.map((x) => x.id)).toEqual(all.map((x) => x.id));
});

test("ошибка предыдущей страницы сохраняет историю и допускает повтор", async ({ api }) => {
  api.respond(route, { items: [message(50)], older_cursor: "older", has_more: true });
  const { result } = renderHookWithClient(() => useChatMessages<ReturnType<typeof message>>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  api.respond(route, { error: { status: 503, message: "Временно недоступно" } });
  act(() => result.current.loadOlder());
  await waitFor(() => expect(result.current.olderError).toBe(true));
  expect(result.current.data).toHaveLength(1);
  expect(result.current.hasOlder).toBe(true);
  api.respond(route, { items: [message(49)], older_cursor: null, has_more: false });
  act(() => result.current.loadOlder());
  await waitFor(() => expect(result.current.data).toHaveLength(2));
  expect(result.current.olderError).toBe(false);
});


const windowPage = (items: ReturnType<typeof message>[], days: number, cutoff: string, older: string | null = null) => ({
  items, older_cursor: older, has_more: Boolean(older), history_days: days, history_cutoff: cutoff,
});
const refreshIds = () => {
  const request = vi.mocked(fetch).mock.calls.at(-1)?.[0];
  return new URL(String(request), "http://localhost").searchParams.getAll("refresh_id");
};

test("сверяет старые строки по кругу, удаляет отсутствующие и всегда обновляет активный ответ", async ({ api }) => {
  const all = Array.from({ length: 150 }, (_, i) => ({ ...message(i), local_status: i === 0 ? "running" : "idle", reactions: [] as { name: string; count: number }[] }));
  api.respond(route, { items: all.slice(100), older_cursor: "older-100", has_more: true });
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<typeof all[number]>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  api.respond(route, { items: all.slice(50, 100), older_cursor: "older-50", has_more: true });
  act(() => result.current.loadOlder());
  await waitFor(() => expect(result.current.data).toHaveLength(100));
  api.respond(route, { items: all.slice(0, 50), older_cursor: null, has_more: false });
  act(() => result.current.loadOlder());
  await waitFor(() => expect(result.current.data).toHaveLength(150));
  api.respond(route, { items: all.slice(100), refreshed: [{ ...all[0], content: "Промежуточный текст" }], removed_ids: [all[1].id], older_cursor: null, has_more: false });
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data?.[0].content).toBe("Промежуточный текст"));
  expect(result.current.data?.some((x) => x.id === all[1].id)).toBe(false);
  expect(refreshIds()).toHaveLength(50);
  expect(refreshIds()).toContain(all[0].id);
  api.respond(route, { items: all.slice(100), refreshed: [{ ...all[0], content: "Готовый ответ", local_status: "idle", reactions: [{ name: "wave", count: 2 }] }, { ...all[70], content: "Правка в Slack" }], older_cursor: null, has_more: false });
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data?.[0].content).toBe("Готовый ответ"));
  expect(result.current.data?.[0].local_status).toBe("idle");
  expect(result.current.data?.[0].reactions).toEqual([{ name: "wave", count: 2 }]);
  expect(result.current.data?.find((x) => x.id === all[70].id)?.content).toBe("Правка в Slack");
  expect(refreshIds()).toHaveLength(50);
  expect(refreshIds()).toContain(all[0].id);
  expect(refreshIds()).toContain(all[70].id);
  // Третий проход посещает оставшуюся часть; объём запросов не растёт с историей.
  const checked = new Set(refreshIds());
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  expect(refreshIds()).toHaveLength(50);
  expect(refreshIds().some((id) => !checked.has(id))).toBe(true);
});

test("истечение окна удаляет из кеша даже строки вне текущей порции сверки", async ({ api }) => {
  const all = Array.from({ length: 100 }, (_, i) => ({ ...message(i), created_at: i === 70 ? "2026-11-21T10:00:00Z" : "2026-12-05T10:00:00Z" }));
  api.respond(route, windowPage(all.slice(50), 15, "2026-11-20T00:00:00Z", "older"));
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<typeof all[number]>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  api.respond(route, windowPage(all.slice(0, 50), 15, "2026-11-20T00:00:00Z"));
  act(() => result.current.loadOlder());
  await waitFor(() => expect(result.current.data).toHaveLength(100));
  api.respond(route, windowPage([all[99]], 15, "2026-11-22T00:00:00Z"));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(99));
  expect(refreshIds()).not.toContain(all[70].id);
  expect(result.current.data?.some((x) => x.id === all[70].id)).toBe(false);
  api.respond(route, windowPage([], 15, "2026-12-06T00:00:00Z"));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(0));
  await waitFor(() => expect(api.queriesOf(route).at(-1)).toEqual({ limit: "50" }));
});

test("смена N скрывает архив сразу, переживает ошибку перезагрузки и восстанавливает курсор при расширении", async ({ api }) => {
  const all = Array.from({ length: 100 }, (_, i) => ({ ...message(i), created_at: i < 97 ? "2026-11-25T00:00:00Z" : "2026-12-05T00:00:00Z" }));
  api.respond(route, windowPage(all.slice(50), 15, "2026-11-20T00:00:00Z", "older"));
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<typeof all[number]>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  let failRestart = true;
  api.respond(route, () => {
    if (!api.queriesOf(route).at(-1)?.after && failRestart) return { error: { status: 503, message: "Ошибка обновления" } };
    return windowPage(all.slice(97), 3, "2026-12-02T00:00:00Z");
  });
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.isError).toBe(true));
  expect(result.current.data?.map((x) => x.id)).toEqual(all.slice(97).map((x) => x.id));
  expect(result.current.hasOlder).toBe(false);
  failRestart = false;
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.isError).toBe(false));
  expect(api.queriesOf(route).at(-1)).toEqual({ limit: "50" });
  api.respond(route, () => api.queriesOf(route).at(-1)?.after
    ? windowPage(all.slice(97), 15, "2026-11-20T00:00:00Z")
    : windowPage(all.slice(50), 15, "2026-11-20T00:00:00Z", "restored"));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  expect(result.current.hasOlder).toBe(true);
  expect(api.queriesOf(route).at(-1)).toEqual({ limit: "50" });
});

test("запоздавшая страница с прежним N не возвращает архив и не затирает новый курсор", async ({ api }) => {
  const all = Array.from({ length: 100 }, (_, i) => ({ ...message(i), created_at: i < 97 ? "2026-11-25T00:00:00Z" : "2026-12-05T00:00:00Z" }));
  api.respond(route, windowPage(all.slice(50), 15, "2026-11-20T00:00:00Z", "older"));
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<typeof all[number]>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  let resolve!: (value: ReturnType<typeof windowPage>) => void;
  api.respond(route, () => new Promise<ReturnType<typeof windowPage>>((done) => { resolve = done; }));
  act(() => { result.current.loadOlder(); result.current.loadOlder(); });
  await waitFor(() => expect(resolve).toBeDefined());
  expect(api.queriesOf(route).filter((x) => x.before)).toHaveLength(1);
  expect(result.current.loadingOlder).toBe(true);
  api.respond(route, windowPage(all.slice(97), 3, "2026-12-02T00:00:00Z"));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(3));
  await act(async () => resolve(windowPage(all.slice(0, 50), 15, "2026-11-20T00:00:00Z", "stale-cursor")));
  await waitFor(() => expect(result.current.loadingOlder).toBe(false));
  expect(result.current.data).toHaveLength(3);
  expect(result.current.hasOlder).toBe(false);
});

test("запоздавшая страница с тем же N не откатывает движущуюся границу истории", async ({ api }) => {
  const fresh = { ...message(99), created_at: "2026-12-05T00:00:00Z" };
  const old = { ...message(0), created_at: "2026-11-21T00:00:00Z" };
  api.respond(route, windowPage([fresh], 15, "2026-11-20T00:00:00Z", "older"));
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<typeof fresh>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(1));
  let resolve!: (value: ReturnType<typeof windowPage>) => void;
  api.respond(route, () => new Promise<ReturnType<typeof windowPage>>((done) => { resolve = done; }));
  act(() => result.current.loadOlder());
  await waitFor(() => expect(resolve).toBeDefined());
  api.respond(route, windowPage([fresh], 15, "2026-11-22T00:00:00Z"));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await act(async () => resolve(windowPage([old], 15, "2026-11-20T00:00:00Z")));
  await waitFor(() => expect(result.current.loadingOlder).toBe(false));
  expect(result.current.data?.map((x) => x.id)).toEqual([fresh.id]);
});


test("пустой кеш получает начальную страницу и её курсор без дополнительной перезагрузки", async ({ api }) => {
  api.respond(route, windowPage([], 3, "2026-12-02T00:00:00Z"));
  const { result, queryClient } = renderHookWithClient(() => useChatMessages<ReturnType<typeof message>>("c1", false));
  await waitFor(() => expect(result.current.data).toHaveLength(0));
  const firstCount = api.queriesOf(route).length;
  api.respond(route, windowPage(Array.from({ length: 50 }, (_, i) => message(i + 50)), 15, "2026-11-20T00:00:00Z", "restored"));
  await act(() => queryClient.invalidateQueries({ queryKey: ["chat", "c1", "messages"] }));
  await waitFor(() => expect(result.current.data).toHaveLength(50));
  expect(result.current.hasOlder).toBe(true);
  expect(api.queriesOf(route).length - firstCount).toBe(1);
  expect(api.queriesOf(route).at(-1)).toEqual({ limit: "50" });
});
