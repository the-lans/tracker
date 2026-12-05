import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";
import { NodeOutputSheet } from "@/components/tasks/NodeOutputSheet";
import { NodeLogEntry } from "@/components/tasks/NodeLogEntry";
import { NodeLogStatus } from "@/lib/types";
import { makeNodeLog } from "@/test/factories";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

test("вместо неопределённого ожидания показан полученный повтор SDK", async ({ api }) => {
  const message = "Повтор 2 из 10: запрос к модели · ошибка API HTTP 503";
  api.respond("GET /tasks/t1/node-logs/progress/activity", {
    node_log_id: "progress", node_status: NodeLogStatus.RUNNING, state: "available",
    truncated: false, last_sequence: 1, next_after: 1, has_more: false,
    events: [{sequence: 1, event_id: "retry", kind: "status", summary: message,
      timestamp: "2026-12-05T00:00:00Z"}],
  });
  renderWithProviders(<NodeLogEntry taskId="t1" log={makeNodeLog({id: "progress", status: NodeLogStatus.RUNNING})} isAgentTurn />);
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(message));
  expect(screen.queryByText("думает…")).not.toBeInTheDocument();
});


test("в ленте активность расположена между промптом и потоком модели", async ({ api }) => {
  api.respond("GET /tasks/t1/node-logs/progress/activity", {
    node_log_id: "progress", node_status: NodeLogStatus.RUNNING, state: "available",
    truncated: false, last_sequence: 0, next_after: 0, has_more: false, events: [],
  });
  const {container} = renderWithProviders(<NodeLogEntry taskId="t1"
    log={makeNodeLog({id: "progress", status: NodeLogStatus.RUNNING, rendered_prompt: "Исходный промпт", llm_output_text: null})}
    streamedText="Частичный ответ" isAgentTurn />);
  const text = container.textContent ?? "";
  expect(text.indexOf("Исходный промпт")).toBeLessThan(text.indexOf("Активность агента"));
  expect(text.indexOf("Активность агента")).toBeLessThan(text.indexOf("Частичный ответ"));
});

test.for(["Исходный промпт", null])("полный вывод: порядок секций при промпте %s", async (prompt, { api }) => {
  api.respond("GET /tasks/t1/node-logs/progress/activity", {
    node_log_id: "progress", node_status: NodeLogStatus.SUCCESS, state: "available",
    truncated: false, last_sequence: 1, next_after: 1, has_more: false,
    events: [{sequence: 1, event_id: "read", kind: "tool_start", summary: "Read", status: "success",
      details: "Подробности чтения", timestamp: "2026-12-05T00:00:00Z"}],
  });
  renderWithProviders(<NodeOutputSheet taskId="t1"
    log={makeNodeLog({id: "progress", status: NodeLogStatus.SUCCESS, rendered_prompt: prompt, llm_output_text: "Финальный ответ"})}
    title="Полный вывод шага" open onOpenChange={() => {}} />);
  await screen.findByText("Чтение файла");
  const dialog = screen.getByRole("dialog");
  const text = dialog.textContent ?? "";
  if (prompt) expect(text.indexOf(prompt)).toBeLessThan(text.indexOf("Промежуточная активность"));
  expect(text.indexOf("Промежуточная активность")).toBeLessThan(text.indexOf("Ответ LLM"));
  expect(dialog.querySelectorAll("details[open]")).toHaveLength(0);
});
