import { useQueryClient } from "@tanstack/react-query";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect } from "vitest";
import { AgentActivity } from "@/components/tasks/AgentActivity";
import { activityRows, compactActivityRows, type ActivityEvent, type ActivityPage } from "@/lib/agentActivity";
import { NodeLogStatus } from "@/lib/types";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const path = "GET /tasks/t1/node-logs/n1/activity";
function event(sequence: number, overrides: Partial<ActivityEvent> = {}): ActivityEvent {
  return { sequence, event_id: `e${sequence}`, kind: "tool_start", summary: "Read", status: "running",
    timestamp: "2026-12-05T00:00:00Z", ...overrides };
}
function page(events: ActivityEvent[], overrides: Partial<ActivityPage> = {}): ActivityPage {
  return { node_log_id: "n1", node_status: NodeLogStatus.RUNNING, state: "available", truncated: false,
    last_sequence: events.at(-1)?.sequence ?? 0, next_after: events.at(-1)?.sequence ?? 0,
    has_more: false, events, ...overrides };
}

function Refresh() {
  const client = useQueryClient();
  return <button onClick={() => void client.invalidateQueries({ queryKey: ["agent-activity", "t1"] })}>Обновить активность</button>;
}

describe("Активность агента", () => {
  test("ветви свёрнуты; ручное раскрытие сохраняется после новых событий", async ({ api }) => {
    api.respond(path, page([event(1, { event_id: "parent", details: "Аргументы чтения" }),
      event(2, { parent_id: "parent", summary: "Grep" })]));
    renderWithProviders(<><Refresh /><AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.RUNNING} /></>);
    await screen.findByText(/Чтение файла/);
    const parent = screen.getByText(/Чтение файла/).closest("details")!;
    expect(screen.queryByText("Аргументы чтения")).not.toBeInTheDocument();
    expect(parent.open).toBe(false);
    fireEvent.click(parent.querySelector("summary")!);
    await waitFor(() => expect(parent.open).toBe(true));
    api.respond(path, page([event(3, { event_id: "parent", tool_call_id: "parent", kind: "tool_finish", status: "success" })]));
    fireEvent.click(screen.getByText("Обновить активность"));
    await waitFor(() => expect(parent.querySelector(":scope > summary .animate-spin")).toBeNull());
    expect(parent.open).toBe(true);
    expect(screen.getByText(/завершено действий: 1/)).toBeInTheDocument();
  });

  test("догружает страницы без дублей и изолирует выбранные шаги", async ({ api }) => {
    let calls = 0;
    api.respond(path, () => ++calls === 1 ? page([event(1)], { has_more: true }) : page([event(1), event(2)]));
    const view = renderWithProviders(<AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.RUNNING} history />);
    await waitFor(() => expect(view.container.querySelectorAll("details")).toHaveLength(2));
    expect(calls).toBe(2);
    api.respond("GET /tasks/t1/node-logs/n2/activity", page([], { node_log_id: "n2", state: "absent" }));
    view.rerender(<AgentActivity taskId="t1" nodeLogId="n2" status={NodeLogStatus.SUCCESS} history />);
    await screen.findByText("Журнал активности для этого шага отсутствует");
    expect(view.container.querySelectorAll("details")).toHaveLength(0);
  });

  test.for(["deleted", "absent"] as const)("история %s имеет понятное состояние", async (state, { api }) => {
    api.respond(path, page([], { state, node_status: NodeLogStatus.SUCCESS }));
    renderWithProviders(<AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.SUCCESS} history />);
    await screen.findByText(state === "deleted" ? "Журнал активности удалён по лимиту хранения" :
      "Журнал активности для этого шага отсутствует");
  });

  test("успех скрывает блок, остановка убирает индикатор работы и сохраняет события", async ({ api }) => {
    api.respond(path, page([event(1)], { truncated: true, node_status: NodeLogStatus.STOPPED }));
    const view = renderWithProviders(<AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.STOPPED} />);
    await screen.findByText("Подробная активность сохранена не полностью");
    expect(view.container.querySelector(".animate-spin")).toBeNull();
    view.rerender(<AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.SUCCESS} />);
    expect(screen.queryByLabelText("Активность агента")).not.toBeInTheDocument();
  });

  test("ожидание решения не завершает ход", async ({ api }) => {
    api.respond(path, page([event(1)], { node_status: NodeLogStatus.AWAITING_DECISION }));
    const view = renderWithProviders(<AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.AWAITING_DECISION} />);
    await screen.findByText("Ожидает решения пользователя");
    expect(view.container.querySelector(".animate-spin")).toBeNull();
  });

  test("связи строятся по идентификаторам; параллельные вызовы остаются разными", () => {
    const rows = activityRows([event(1, { event_id: "a" }), event(2, { event_id: "b" }),
      event(3, { event_id: "c", parent_id: "a" }),
      event(4, { event_id: "a", tool_call_id: "a", kind: "tool_finish", status: "failed" })]);
    expect(rows).toHaveLength(2);
    expect(rows[0].children[0].id).toBe("c");
    expect(rows[0].status).toBe("failed");
    expect(rows[1].status).toBe("running");
  });
});


test("завершённые действия группируются, текущая операция остаётся отдельно", () => {
  const rows = activityRows([
    event(1, { event_id: "a", status: "success" }),
    event(2, { event_id: "b", status: "failed" }),
    event(3, { event_id: "c", status: "running" }),
  ]);
  const compact = compactActivityRows(rows);
  expect(compact).toHaveLength(2);
  expect(compact[0].summary).toBe("Выполнено действий: 2 · ошибок: 1");
  expect(compact[0].children.map((row) => row.id)).toEqual(["a", "b"]);
  expect(compact[1].id).toBe("c");
});


test("выбор раскрытия привязан к участникам группы при завершении более ранней операции", () => {
  const rows = activityRows([
    event(1, { event_id: "a", status: "running" }),
    event(2, { event_id: "b", status: "success" }),
    event(3, { event_id: "c", status: "success" }),
  ]);
  const before = compactActivityRows(rows);
  expect(before[1].children.map((row) => row.id)).toEqual(["b", "c"]);
  const choices = { b: true, c: true };
  rows[0].status = "success";
  const after = compactActivityRows(rows, choices);
  expect(after[0].children.some((row) => choices[row.id as keyof typeof choices])).toBe(true);
  const closed = compactActivityRows(rows, { b: false, c: false });
  expect(closed[0].children.some((row) => ({ b: false, c: false })[row.id as "b" | "c"])).toBe(false);
  const separate = compactActivityRows(rows, { a: false, b: true, c: true });
  expect(separate).toHaveLength(2);
});


test.for([true, false])("группа сохраняет ручное раскрытие %s при завершении более раннего инструмента", async (opened, { api }) => {
  const initial = [
    event(1, { event_id: "a", summary: "Grep" }),
    event(2, { event_id: "b", status: "success" }),
    event(3, { event_id: "c", status: "success" }),
  ];
  api.respond(path, page(initial));
  renderWithProviders(<><Refresh /><AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.RUNNING} /></>);
  const group = (await screen.findByText("Выполнено действий: 2")).closest("details")!;
  fireEvent.click(group.querySelector("summary")!);
  await waitFor(() => expect(group.open).toBe(true));
  if (!opened) {
    fireEvent.click(group.querySelector("summary")!);
    await waitFor(() => expect(group.open).toBe(false));
  }
  api.respond(path, page([event(4, { kind: "tool_finish", tool_call_id: "a", status: "success" })]));
  fireEvent.click(screen.getByText("Обновить активность"));
  const merged = (await screen.findByText("Выполнено действий: 3")).closest("details")!;
  await waitFor(() => expect(merged.open).toBe(opened));
});


test("повторы SDK обновляют текущий текст блока активности", async ({ api }) => {
  const first = "Повтор 1 из 10: запрос к модели · ошибка API HTTP 503";
  const second = "Повтор 2 из 10: запрос к модели · пауза перед повтором 2 с";
  api.respond(path, page([event(1, { kind: "status", status: undefined, summary: first })]));
  renderWithProviders(<><Refresh /><AgentActivity taskId="t1" nodeLogId="n1" status={NodeLogStatus.RUNNING} /></>);
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(first));
  api.respond(path, page([event(2, { kind: "status", status: undefined, summary: second })]));
  fireEvent.click(screen.getByText("Обновить активность"));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(second));
  expect(screen.getByRole("status")).not.toHaveTextContent(first);
});
