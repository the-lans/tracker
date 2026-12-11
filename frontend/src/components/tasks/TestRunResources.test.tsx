import { test } from "@/test/fixtures";
import { expect } from "vitest";
import { screen } from "@testing-library/react";
import { renderWithProviders } from "@/test/renderWithProviders";
import { TestRunResources } from "./TestRunResources";
import type { RunResources } from "@/lib/types";

const MIB = 1024 ** 2;
const totals = { ram_bytes: 700 * MIB, swap_bytes: 400 * MIB, combined_bytes: 1100 * MIB,
  ram_peak_bytes: 800 * MIB, swap_peak_bytes: 500 * MIB, combined_peak_bytes: 1200 * MIB };
const resources: RunResources = {
  measured_at: "2026-12-11T12:00:00Z", collection_error: null, finalized: true,
  phases: [{ phase: "preparation", started_at: "2026-12-11T12:00:00Z", finished_at: "2026-12-11T12:00:01Z", duration_seconds: 1.2 }],
  phase: "tests", diagnosis: { category: "test_failure", phase: "tests", exit_code: 1,
    reason: "Команда сообщила о провале проверки согласно профилю" },
  system_memory: { ...totals, measured_at: "2026-12-11T12:00:00Z", budget_bytes: 1024 * MIB,
    budget_exceeded: true, active_runs: 3, parallel_limit: 3, estimated_runs_bytes: 384 * MIB,
    host_available_ram_bytes: 500 * MIB, host_free_swap_bytes: 4000 * MIB,
    components: { application: totals } },
  containers: [{ id: "app", name: "test-app", service: "app", measured_at: "2026-12-11T12:00:00Z",
    status: "exited", memory_bytes: null, memory_peak_bytes: 800 * MIB, memory_limit_bytes: null,
    swap_bytes: null, swap_peak_bytes: 500 * MIB, combined_bytes: null, combined_peak_bytes: 1200 * MIB,
    cpu_percent: null, cpu_peak_percent: 50, cpu_limit: 1, pids: null, pids_limit: 128,
    exit_code: 1, oom_killed: false, health: null, error: null, logs: null }],
};

test("причина видна сразу; RAM, swap и превышение бюджета не смешиваются с OOM", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs/run", { resource_usage: resources });
  const { user } = renderWithProviders(<TestRunResources resources={resources} taskId="task" runId="run" />);
  expect(screen.getByText(/Команда сообщила о провале проверки/)).toBeVisible();
  const summary = screen.getByText("Ресурсы контейнеров", { selector: "summary" });
  expect(summary.parentElement).not.toHaveAttribute("open");
  await user.click(summary);
  expect(screen.getByText(/Слоты 3 \/ 3/)).toBeVisible();
  expect(screen.getByText(/Это не подтверждение OOM/)).toBeVisible();
  expect(screen.getByText("1.2 с")).toBeVisible();
  expect(screen.getByText("Swap / пик")).toBeVisible();
  expect(screen.getByText("RAM + swap / пик")).toBeVisible();
  expect(screen.getByText(/Без индивидуального лимита/)).toBeVisible();
  expect(screen.queryByText("OOM: нехватка памяти")).not.toBeInTheDocument();
});

test("старые снимки без swap остаются доступны", () => {
  const old = { ...resources, system_memory: undefined, diagnosis: undefined };
  renderWithProviders(<TestRunResources resources={old} taskId="task" runId="old" />);
  expect(screen.getByText("Ресурсы контейнеров", { selector: "summary" })).toBeInTheDocument();
});

test("сбой очистки после успешной сборки показан как инфраструктурная причина", () => {
  const snapshot: RunResources = { ...resources, phase: "builder_cleanup", diagnosis: {
    category: "infrastructure", phase: "builder_cleanup", exit_code: null,
    reason: "Сборка завершена; сбой очистки сборщика BuildKit",
  } };
  renderWithProviders(<TestRunResources resources={snapshot} taskId="task" runId="cleanup" />);
  expect(screen.getByText("Очистка сборщика:")).toBeVisible();
  expect(screen.getByText(/Сборка завершена; сбой очистки сборщика BuildKit/)).toBeVisible();
  expect(screen.queryByText(/Сборка не завершена/)).not.toBeInTheDocument();
});
