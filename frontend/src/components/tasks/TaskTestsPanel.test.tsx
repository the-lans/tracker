import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";
import { TaskTestsPanel } from "@/components/tasks/TaskTestsPanel";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

test("ожидание лимита отображается и может быть остановлено", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id: "run", task_id: "task", repository_id: "repo", check: "unit", source: "ci-agent",
    status: "awaiting_limit", cleanup_status: "pending", cleanup_error: null,
    exit_code: null, logs: "", error: "CI-агент ожидает освобождения лимита",
    report_files: [], created_at: "2026-11-28T12:00:00Z", started_at: null, finished_at: null,
  }]);
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  await screen.findByText(/Ждёт лимита/);
  await user.click(screen.getByRole("button", { name: "Остановить" }));
  await waitFor(() => expect(api.mutations()).toEqual([
    { method: "POST", path: "/tasks/task/test-runs/run/stop", body: undefined },
  ]));
});

test("сбой сводки не скрывает результат проверки и её журнал", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id: "run", task_id: "task", repository_id: "repo", check: "unit", source: "ci-agent",
    status: "failed", cleanup_status: "done", cleanup_error: null,
    exit_code: 1, logs: "", error: "Проверки не прошли",
    summary: "3 теста не прошли", summary_error: "Model unavailable",
    log_artifact: "test-logs/run.log",
    termination_reason: "signal", report_files: [],
    created_at: "2026-11-28T12:00:00Z", started_at: null, finished_at: null,
  }]);
  renderWithProviders(<TaskTestsPanel taskId="task" />);
  await screen.findByText("3 теста не прошли");
  expect(screen.getByText(/Сводка модели недоступна/)).toBeInTheDocument();
  expect(screen.getByText("Проверки не прошли")).toBeInTheDocument();
  expect(screen.getByText(/Процесс получил сигнал/)).toBeInTheDocument();
  expect(screen.getByText("Логи")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Скачать полный журнал" }))
    .toHaveAttribute("href", "/api/tasks/task/artifacts/test-logs/run.log");
});
