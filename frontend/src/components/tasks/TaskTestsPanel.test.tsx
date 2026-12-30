import { screen, waitFor, within } from "@testing-library/react";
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

const timeCases = [
  { status: "queued", started: null, finished: null, duration: "—" },
  { status: "running", started: "2026-11-28T12:01:00Z", finished: null, duration: "—" },
  ...["passed", "failed", "cancelled", "timed_out", "ci_error", "check_error"].map((status) => ({
    status, started: "2026-11-28T23:59:30Z", finished: "2026-11-29T00:01:00Z", duration: "1 мин 30 с",
  })),
  { status: "passed", started: null, finished: "2026-11-29T00:01:00Z", duration: "—" },
  { status: "cancelled", started: null, finished: null, duration: "—" },
];

for (const { status, started, finished, duration } of timeCases) {
  test(`время прогона: ${status}, начало ${started}, завершение ${finished}`, async ({ api }) => {
    api.respond("GET /tasks/task/test-runs", [{
      id: "run", task_id: "task", repository_id: "repo", check: "unit", source: "manual",
      status, cleanup_status: "done", cleanup_error: null, exit_code: null, logs: "", error: null,
      report_files: [], created_at: "2026-11-28T12:00:00Z", started_at: started, finished_at: finished,
    }]);
    renderWithProviders(<TaskTestsPanel taskId="task" />);
    await screen.findByText("Начало");
    const value = (label: string) => within(screen.getByText(label).parentElement!).getByRole("definition");
    expect(value("Длительность")).toHaveTextContent(duration);
    expect(value("Начало").textContent === "—").toBe(started === null);
    expect(value("Завершение").textContent === "—").toBe(finished === null);
    expect(screen.getByText(/Создан:/)).toBeInTheDocument();
  });
}

test("диагностика контейнера остаётся доступной после очистки прогона", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id: "run", task_id: "task", repository_id: "repo", check: "integration", source: "manual",
    status: "ci_error", cleanup_status: "done", cleanup_error: null, exit_code: 1,
    logs: "", error: "OOM", report_files: [], created_at: "2026-12-08T12:00:00Z",
    started_at: null, finished_at: null,
    resource_usage: {
      measured_at: "2026-12-08T12:01:00Z", finalized: true, collection_error: null,
      containers: [{
        id: "mysql", name: "tracker-check-mysql", service: "master_db",
        measured_at: "2026-12-08T12:01:00Z", status: "exited",
        memory_bytes: null, memory_peak_bytes: 250 * 1024 ** 2,
        memory_limit_bytes: 256 * 1024 ** 2, cpu_percent: null, cpu_peak_percent: 23,
        cpu_limit: 0.25, pids: null, pids_limit: 128, exit_code: 1, oom_killed: true,
        health: null, error: null, logs: "Unable to start server",
      }],
    },
  }]);
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  const summary = await screen.findByText("Ресурсы контейнеров", { selector: "summary" });
  expect(summary.parentElement).not.toHaveAttribute("open");
  await user.click(summary);
  expect(screen.getByText("OOM: нехватка памяти")).toBeInTheDocument();
  expect(screen.getByText(/250.0 МиБ/)).toBeInTheDocument();
  expect(screen.getByText(/CPU 100% = одно ядро/)).toBeInTheDocument();
  await user.click(screen.getByText(/Диагностика: master_db/));
  expect(screen.getByText("Unable to start server")).toBeVisible();
});


test("точечный запуск без профиля показывает команду и журнал в общей вкладке", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id:"focused", task_id:"task", repository_id:"repo", check:"focused", source:"agent",
    command:"tracker-prepare-python && .venv/bin/pytest tests/test_feature.py -q",
    status:"passed", cleanup_status:"done", cleanup_error:null, exit_code:0, logs:"", error:null,
    report_files:[], created_at:"2026-12-09T01:00:00Z", started_at:null, finished_at:null,
  }]);
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  const summary = await screen.findByText("Команда проверки", { selector:"summary" });
  expect(summary.parentElement).not.toHaveAttribute("open");
  await user.click(summary);
  expect(screen.getByText("tracker-prepare-python && .venv/bin/pytest tests/test_feature.py -q")).toBeVisible();
  expect(screen.getByText("Логи")).toBeVisible();
  expect(screen.getByText(/Агент может запускать точечные проверки/)).toBeVisible();
});


test("повтор после инфраструктурного сбоя показывает исходную причину и доступную остановку", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id:"retry", task_id:"task", repository_id:"repo", check:"focused", source:"agent",
    command:"pytest tests/test_feature.py -q", status:"retrying", cleanup_status:"done", cleanup_error:null,
    exit_code:null, logs:"", error:"Повтор 1 из 1 через 5 с", report_files:[],
    created_at:"2026-12-09T01:00:00Z", started_at:null, finished_at:null,
    infrastructure_attempts:[{attempt:1,reason:"infrastructure_unavailable",error:"Соединение с Docker потеряно",exit_code:125,started_at:null,finished_at:null}],
  }]);
  const { user }=renderWithProviders(<TaskTestsPanel taskId="task" />);
  expect(await screen.findByText("Ожидает повтора")).toBeVisible();
  const summary=screen.getByText("Повторы после сбоев инфраструктуры (1)", {selector:"summary"});
  expect(summary.parentElement).not.toHaveAttribute("open");
  await user.click(summary);
  expect(screen.getByText(/Соединение с Docker потеряно/)).toBeVisible();
  await user.click(screen.getByRole("button", {name:"Остановить"}));
  await waitFor(()=>expect(api.mutations()).toContainEqual({method:"POST",path:"/tasks/task/test-runs/retry/stop",body:undefined}));
});


test("большие ошибки не растягивают карточку и не убирают скачивание полного журнала", async ({ api }) => {
  const long = "Сбой исполнителя проверки\n" + "ошибка\n".repeat(1000) + "СКРЫТЫЙ_ХВОСТ";
  api.respond("GET /tasks/task/test-runs", [{
    id:"big-error", task_id:"task", repository_id:"repo", check:"focused", source:"agent",
    status:"ci_error", cleanup_status:"failed", cleanup_error:long, error:long, exit_code:125,
    logs:"", report_files:[], log_artifact:"test-logs/big-error.log",
    created_at:"2026-12-09T01:00:00Z", started_at:null, finished_at:null,
  }]);
  renderWithProviders(<TaskTestsPanel taskId="task" />);
  const alerts = await screen.findAllByRole("alert");
  expect(alerts).toHaveLength(2);
  for (const alert of alerts) expect(alert).not.toHaveAttribute("open");
  expect(screen.queryByText(/СКРЫТЫЙ_ХВОСТ/)).not.toBeInTheDocument();
  expect(screen.getByRole("link", {name:"Скачать полный журнал"})).toHaveAttribute("href", "/api/tasks/task/artifacts/test-logs/big-error.log");
});

const stoppingRun = {
  id: "stopping", task_id: "task", repository_id: "repo", check: "unit", source: "manual",
  status: "running", cleanup_status: "pending", cleanup_error: null, cancel_requested: true,
  exit_code: null, logs: "", error: null, report_files: [],
  created_at: "2026-12-14T09:00:00Z", started_at: "2026-12-14T09:01:00Z", finished_at: null,
};

for (const status of ["queued", "awaiting_limit", "agent", "preparing", "running", "retrying"]) {
  test(`принятая остановка ${status} видна после открытия панели`, async ({ api }) => {
    api.respond("GET /tasks/task/test-runs", [{ ...stoppingRun, status }]);
    const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
    const button = await screen.findByRole("button", { name: "Останавливается…" });
    expect(button).toBeDisabled();
    await user.click(button);
    expect(api.mutations()).toEqual([]);
  });
}

test("нажатие сразу показывает принятую остановку и не повторяет запрос", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{ ...stoppingRun, cancel_requested: false }]);
  let finish: ((value: unknown) => void) | undefined;
  api.respond("POST /tasks/task/test-runs/stopping/stop", () => new Promise((resolve) => { finish = resolve; }));
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  await user.click(await screen.findByRole("button", { name: "Остановить" }));
  expect(screen.getByRole("button", { name: "Останавливается…" })).toBeDisabled();
  api.respond("GET /tasks/task/test-runs", [stoppingRun]);
  finish?.(stoppingRun);
  await waitFor(() => expect(screen.getByRole("button", { name: "Останавливается…" })).toBeDisabled());
  await user.click(screen.getByRole("button", { name: "Останавливается…" }));
  expect(api.mutations()).toHaveLength(1);
});

test("ошибка запроса остановки возвращает доступную кнопку", async ({ api, toasts }) => {
  api.respond("GET /tasks/task/test-runs", [{ ...stoppingRun, cancel_requested: false }]);
  api.respond("POST /tasks/task/test-runs/stopping/stop", { error: { status: 503, message: "Сервер недоступен" } });
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  await user.click(await screen.findByRole("button", { name: "Остановить" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Остановить" })).toBeEnabled());
  expect(toasts.error).toHaveBeenCalled();
});

for (const status of ["passed", "failed", "cancelled", "timed_out", "ci_error"]) {
  test(`завершённый ${status} не предлагает повторную остановку`, async ({ api }) => {
    api.respond("GET /tasks/task/test-runs", [{ ...stoppingRun, status, cleanup_status: "done" }]);
    renderWithProviders(<TaskTestsPanel taskId="task" />);
    await screen.findByText("Начало");
    expect(screen.queryByRole("button", { name: /Остановить|Останавливается/ })).not.toBeInTheDocument();
  });
}

for (const phase of ["diagnostics", "reports", "cleanup", "done"] as const) {
  test(`итог команды сохраняется при этапе ${phase}`, async ({ api }) => {
    api.respond("GET /tasks/task/test-runs", [{
      ...stoppingRun, status: "ci_error", cleanup_status: "failed", error: "Ошибка отчёта",
      execution_result: { status: "passed", command_started: true, phase, exit_code: 0,
        attempt_started_at: "2026-12-14T09:00:00Z", completed_at: "2026-12-14T09:01:00Z",
        finalization_error: "Ошибка отчёта" },
    }]);
    renderWithProviders(<TaskTestsPanel taskId="task" />);
    expect(await screen.findByText(/Тесты прошли/)).toBeVisible();
    expect(screen.getAllByText("Ошибка отчёта")).toHaveLength(1);
  });
}

const coverageCases = [
  { name: "успех тестов при провале покрытия", passed: 24, failed: 0, errors: 0, coverage_failed: true, showCoverage: true },
  { name: "падение теста", passed: 23, failed: 1, errors: 0, coverage_failed: true, showCoverage: false },
  { name: "ошибка фикстуры", passed: 23, failed: 0, errors: 1, coverage_failed: true, showCoverage: false },
  { name: "нет выполненных тестов", passed: 0, failed: 0, errors: 0, coverage_failed: true, showCoverage: false },
  { name: "другая ошибка команды", passed: 24, failed: 0, errors: 0, coverage_failed: false, showCoverage: false },
  { name: "ошибка следующей команды при провале покрытия", passed: 24, failed: 0, errors: 0, coverage_failed: true, showCoverage: false },
];
for (const { name, showCoverage, ...summary } of coverageCases) {
  test(`итог покрытия: ${name}`, async ({ api }) => {
    api.respond("GET /tasks/task/test-runs", [{
      id: "run", task_id: "task", repository_id: "repo", check: "integration", source: "manual",
      status: showCoverage ? "passed" : "failed", cleanup_status: "done", cleanup_error: null,
      exit_code: showCoverage ? 0 : 1, logs: "", error: null, report_files: [],
      created_at: "2026-12-17T12:00:00Z", started_at: "2026-12-17T12:00:00Z", finished_at: "2026-12-17T12:01:00Z",
      execution_result: { status: showCoverage ? "passed" : "failed", command_started: true, phase: "done", exit_code: showCoverage ? 0 : 1,
        attempt_started_at: "2026-12-17T12:00:00Z", completed_at: "2026-12-17T12:01:00Z",
        pytest_summary: summary },
    }]);
    renderWithProviders(<TaskTestsPanel taskId="task" />);
    await screen.findByText(/Код завершения/);
    if (showCoverage) {
      expect(screen.getByText("Успешно")).toBeInTheDocument();
      expect(screen.getAllByText(/Тесты прошли/).length).toBeGreaterThan(0);
      expect(screen.getByText("Порог покрытия не достигнут")).toBeInTheDocument();
      expect(screen.queryByText("Тесты не прошли")).not.toBeInTheDocument();
    } else {
      expect(screen.getByText("Тесты не прошли")).toBeInTheDocument();
      expect(screen.queryByText("Порог покрытия не достигнут")).not.toBeInTheDocument();
      expect(screen.queryByText(/Тесты прошли/)).not.toBeInTheDocument();
    }
  });
}

test("удалённый прогон показывает jobs и повтор в общей карточке", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id: "run", task_id: "task", repository_id: "repo", check: "unit_lint", source: "agent", provider: "gitlab",
    revision: "a".repeat(40), status: "passed", cleanup_status: "done", cleanup_error: null,
    exit_code: 0, logs: "", error: null, report_files: [], attempts: [],
    created_at: "2026-12-18T12:00:00Z", started_at: null, finished_at: "2026-12-18T12:01:00Z",
    remote: { ref: "feature/test", web_url: "https://gitlab.example/pipeline/42", poll_errors: 0, report: null, jobs: [
      { id: 1, name: "test:unit", status: "success", duration: 12, queued_duration: 3, web_url: "https://gitlab.example/jobs/1" },
    ] },
  }]);
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  await screen.findByRole("link", { name: "Открыть pipeline" });
  await user.click(screen.getByText("Проверки GitLab (1)"));
  expect(screen.getByText("test:unit · Успешно")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Скачать журнал" })).toHaveAttribute("href", "/api/tasks/task/test-runs/run/gitlab/jobs/1/log");
  expect(screen.queryByText("Логи", { exact: true })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Повторить проверку" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "POST", path: "/tasks/task/test-runs/run/retry", body: undefined }));
});

test("предыдущая попытка сохраняет отдельные ссылки на журнал и отчёт", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id: "run", task_id: "task", repository_id: "repo", check: "unit", source: "agent",
    status: "passed", cleanup_status: "done", exit_code: 0, logs: "", error: null,
    report_files: ["test-runs/run/attempt-2/junit.xml"],
    attempts: [{ status: "failed", log_artifact: "test-logs/run.log", report_files: ["test-runs/run/junit.xml"] }],
    created_at: "2026-12-18T12:00:00Z", started_at: null, finished_at: null,
  }]);
  renderWithProviders(<TaskTestsPanel taskId="task" />);
  await screen.findByText("Предыдущие попытки (1)");
  expect(screen.getByRole("link", { name: "Журнал", hidden: true })).toHaveAttribute("href", "/api/tasks/task/artifacts/test-logs/run.log");
  const reports = screen.getAllByRole("link", { name: "junit.xml", hidden: true });
  expect(reports.map(link => link.getAttribute("href"))).toContain("/api/tasks/task/artifacts/test-runs/run/junit.xml");
  expect(reports.map(link => link.getAttribute("href"))).toContain("/api/tasks/task/artifacts/test-runs/run/attempt-2/junit.xml");
});

for (const provider of ["tracker", "gitlab"]) {
  test(`переключение ${provider}: причина видна отдельно от результата`, async ({ api }) => {
    api.respond("GET /tasks/task/test-runs", [{
      id: "run", task_id: "task", repository_id: "repo", check: "unit_lint", source: "agent", provider,
      status: "passed", cleanup_status: "done", exit_code: 0, logs: "", error: null,
      report_files: [], created_at: "2026-12-20T12:00:00Z", started_at: null, finished_at: null,
      remote: { ref: "feature/test", sha: "abc", jobs: [], executor_switches: 1,
        fallback_reason: provider === "gitlab" ? "Отсутствует Go; выполнен полный набор вместо точечного" : "TEST_ONLY pipeline пуст" },
    }]);
    renderWithProviders(<TaskTestsPanel taskId="task" />);
    expect(await screen.findByText(provider === "gitlab" ? /Переключение локально → GitLab TEST_ONLY/ : /Переключение GitLab → локально/)).toBeVisible();
    expect(screen.getByText(/Причина:/)).toHaveTextContent(provider === "gitlab" ? "полный набор вместо точечного" : "TEST_ONLY pipeline пуст");
    expect(screen.getByText(/Успешно/)).toBeInTheDocument();
  });
}


test("подготовка переключения показывает восстановление вместо окончательной ошибки", async ({ api }) => {
  api.respond("GET /tasks/task/test-runs", [{
    id: "run", task_id: "task", repository_id: "repo", check: "unit", source: "agent",
    status: "retrying", cleanup_status: "done", cleanup_error: null,
    exit_code: 127, logs: "go: not found", error: "Инструмент отсутствует",
    remote: { fallback_pending: true }, report_files: [],
    created_at: "2026-12-21T12:00:00Z", started_at: null, finished_at: null,
  }]);
  renderWithProviders(<TaskTestsPanel taskId="task" />);
  expect(await screen.findByText(/Проверяем возможность переключения в GitLab/)).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Остановить" })).toBeEnabled();
});

test("после очистки журналов показывает причину и сохраняет итог", async ({ api }) => {
  const run = {
    id: "expired", task_id: "task", repository_id: "repo", check: "unit", source: "agent",
    status: "passed", cleanup_status: "done", exit_code: 0, logs: "", error: null,
    summary: "Проверки прошли", log_artifact: null, logs_cleaned_at: "2026-12-30T12:00:00Z",
    report_files: [], created_at: "2026-12-20T12:00:00Z", started_at: null,
    finished_at: "2026-12-20T13:00:00Z",
  };
  api.respond("GET /tasks/task/test-runs", [run]);
  api.respond("GET /tasks/task/test-runs/expired", run);
  const { user } = renderWithProviders(<TaskTestsPanel taskId="task" />);
  await user.click(await screen.findByText("Логи", { exact: true }));
  expect(await screen.findByText("Логи удалены по сроку хранения. Итог проверки сохранён.")).toBeInTheDocument();
  expect(screen.getByText("Проверки прошли")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Скачать полный журнал" })).not.toBeInTheDocument();
});
