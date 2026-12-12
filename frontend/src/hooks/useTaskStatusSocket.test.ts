import { QueryObserver } from "@tanstack/react-query";
import { act } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useTaskOutputStream, useTaskStatusSocket } from "@/hooks/useTaskStatusSocket";
import { TaskStatus, type Task } from "@/lib/types";
import { FakeWebSocket, stubWebSocket } from "@/test/fakeWebSocket";
import { makeTask } from "@/test/factories";
import { createTestQueryClient, renderHookWithClient } from "@/test/renderWithProviders";

const RECONNECT_DELAY_MS = 3000;

/** Ключи, которые событие статуса обязано перечитать. */
const REFRESHED_KEYS = [
  ["tasks", "list", "all"],
  ["tasks", "t1", "node-logs"],
  ["tasks", "t1", "manual-queue"],
  ["tasks", "t1", "artifacts"],
  ["tasks", "t1", "repositories"],
  ["tasks", "awaiting-count"],
];

function renderSocket({ withTask = true } = {}) {
  const taskId = withTask ? "t1" : undefined;
  const queryClient = createTestQueryClient();
  queryClient.setQueryData<Task>(["tasks", "detail", "t1"], makeTask({ status: TaskStatus.IN_PROGRESS }));
  for (const key of REFRESHED_KEYS) queryClient.setQueryData(key, []);
  const view = renderHookWithClient(
    ({ id }: { id: string | undefined }) => {
      useTaskStatusSocket(id);
      return useTaskOutputStream("t1");
    },
    { queryClient, initialProps: { id: taskId } },
  );
  return view;
}

/** TanStack Query уведомляет подписчиков через таймер — при подменённых таймерах его нужно прокрутить. */
function flushRender() {
  act(() => vi.advanceTimersByTime(0));
}

describe("useTaskStatusSocket", () => {
  beforeEach(() => {
    stubWebSocket();
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("cookie handshake без токена в сообщении или адресе", () => {
    renderSocket();
    const socket = FakeWebSocket.latest();

    socket.open();

    expect(socket.url).toBe(`ws://${window.location.host}/ws/tasks/t1/status`);
    expect(socket.sent).toEqual([]);
  });

  it("без задачи соединения нет", () => {
    renderSocket({ withTask: false });

    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it("смена статуса обновляет задачу и перечитывает ленту, списки, артефакты и репозитории", () => {
    const { queryClient } = renderSocket();

    act(() => FakeWebSocket.latest().receive({ type: "status", task_id: "t1", status: TaskStatus.PLAN_REVIEW }));

    expect(queryClient.getQueryData<Task>(["tasks", "detail", "t1"])?.status).toBe(TaskStatus.PLAN_REVIEW);
    for (const key of REFRESHED_KEYS) {
      expect(queryClient.getQueryState(key)?.isInvalidated, key.join("/")).toBe(true);
    }
  });

  it("смена аккаунта обновляет задачу и перечитывает аккаунты, статус не трогает", () => {
    const { queryClient } = renderSocket();
    queryClient.setQueryData(["llm-accounts"], []);

    act(() =>
      FakeWebSocket.latest().receive({ type: "llm_account", task_id: "t1", current_llm_account_id: "a2" }),
    );

    const task = queryClient.getQueryData<Task>(["tasks", "detail", "t1"]);
    expect([task?.current_llm_account_id, task?.status]).toEqual(["a2", TaskStatus.IN_PROGRESS]);
    expect(queryClient.getQueryState(["llm-accounts"])?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(["tasks", "t1", "node-logs"])?.isInvalidated).toBe(false);
  });

  it.for([true, false])("чат в «Уточняется» (chat_active=%s) обновляет задачу, ленту и репозитории, статус не трогает", (active) => {
    const { queryClient } = renderSocket();

    act(() => FakeWebSocket.latest().receive({ type: "chat", task_id: "t1", chat_active: active }));

    const task = queryClient.getQueryData<Task>(["tasks", "detail", "t1"]);
    expect([task?.chat_active, task?.status]).toEqual([active, TaskStatus.IN_PROGRESS]);
    expect(queryClient.getQueryState(["tasks", "t1", "node-logs"])?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(["tasks", "t1", "repositories"])?.isInvalidated).toBe(true);
  });

  it("фрагменты ответа копятся по записи лога и не сбрасываются сменой статуса", () => {
    const { result } = renderSocket();
    const socket = FakeWebSocket.latest();

    act(() => {
      socket.receive({ type: "output_delta", node_log_id: "log1", text: "Добавляю " });
      socket.receive({ type: "output_delta", node_log_id: "log2", text: "Другой ход" });
      socket.receive({ type: "status", task_id: "t1", status: TaskStatus.PAUSED });
      socket.receive({ type: "output_delta", node_log_id: "log1", text: "кнопку" });
    });
    flushRender();

    expect(result.current).toEqual({ log1: "Добавляю кнопку", log2: "Другой ход" });
  });

  it("сообщение не в JSON игнорируется, следующие обрабатываются", () => {
    const { result } = renderSocket();
    const socket = FakeWebSocket.latest();

    act(() => {
      socket.receive("not json");
      socket.receive({ type: "output_delta", node_log_id: "log1", text: "ok" });
    });
    flushRender();

    expect(result.current).toEqual({ log1: "ok" });
  });

  describe("обрыв соединения", () => {
    it("переподключается через паузу и снова авторизуется", () => {
      renderSocket();

      FakeWebSocket.latest().drop(1006);
      vi.advanceTimersByTime(RECONNECT_DELAY_MS - 1);
      expect(FakeWebSocket.instances).toHaveLength(1);
      vi.advanceTimersByTime(1);
      expect(FakeWebSocket.instances).toHaveLength(2);
      FakeWebSocket.latest().open();

      expect(FakeWebSocket.latest().sent).toHaveLength(0);
    });

    it.each([4401, 4404])("код %i — без переподключения", (code) => {
      renderSocket();

      FakeWebSocket.latest().drop(code);
      vi.advanceTimersByTime(RECONNECT_DELAY_MS * 3);

      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    it("уход со страницы закрывает сокет и отменяет переподключение", () => {
      const { unmount } = renderSocket();
      const first = FakeWebSocket.latest();
      first.drop(1006);
      vi.advanceTimersByTime(RECONNECT_DELAY_MS);
      const second = FakeWebSocket.latest();

      unmount();
      vi.advanceTimersByTime(RECONNECT_DELAY_MS * 3);

      expect(second.closed).toBe(true);
      expect(FakeWebSocket.instances).toHaveLength(2);
    });

    it("уход со страницы во время паузы отменяет переподключение", () => {
      const { unmount } = renderSocket();

      FakeWebSocket.latest().drop(1006);
      unmount();
      vi.advanceTimersByTime(RECONNECT_DELAY_MS * 3);

      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    it("смена задачи — новое соединение, старое закрыто", () => {
      const { rerender } = renderSocket();
      const first = FakeWebSocket.latest();

      rerender({ id: "t2" });

      expect(first.closed).toBe(true);
      expect(FakeWebSocket.latest().url).toContain("/ws/tasks/t2/status");
      expect(FakeWebSocket.instances).toHaveLength(2);
    });
  });
});

it("уведомление активности и переподключение перечитывают только журнал текущей задачи", () => {
  stubWebSocket();
  vi.useFakeTimers();
  try {
    const { queryClient } = renderSocket();
    const key = ["agent-activity", "t1", "log1"];
    const other = ["agent-activity", "t2", "log2"];
    queryClient.setQueryData(key, { events: [] });
    queryClient.setQueryData(other, { events: [] });
    act(() => FakeWebSocket.latest().receive({ type: "activity_changed", node_log_id: "log1", sequence: 12 }));
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
    expect(queryClient.getQueryState(other)?.isInvalidated).toBe(false);
    queryClient.setQueryData(key, { events: [] });
    act(() => { FakeWebSocket.latest().drop(1006); vi.advanceTimersByTime(RECONNECT_DELAY_MS); });
    act(() => FakeWebSocket.latest().open());
    expect(queryClient.getQueryState(key)?.isInvalidated).toBe(true);
  } finally { vi.useRealTimers(); }
});


it("частые уведомления не отменяют уже идущую загрузку активности", async () => {
  stubWebSocket();
  const { queryClient, unmount } = renderSocket();
  const key = ["agent-activity", "t1", "log1"];
  queryClient.setQueryData(key, { sequence: 0 });
  let finish!: (value: { sequence: number }) => void;
  let cancelled = 0;
  const observer = new QueryObserver(queryClient, {
    queryKey: key,
    queryFn: ({ signal }) => new Promise<{ sequence: number }>((resolve) => {
      finish = resolve;
      signal.addEventListener("abort", () => { cancelled++; });
    }),
  });
  const unsubscribe = observer.subscribe(() => {});
  try {
    for (let sequence = 1; sequence <= 10; sequence++) {
      act(() => FakeWebSocket.latest().receive({ type: "activity_changed", node_log_id: "log1", sequence }));
    }
    act(() => FakeWebSocket.latest().open());
    expect(cancelled).toBe(0);
    await act(async () => { finish({ sequence: 10 }); });
    expect(queryClient.getQueryData(key)).toEqual({ sequence: 10 });
  } finally { unsubscribe(); unmount(); }
});
