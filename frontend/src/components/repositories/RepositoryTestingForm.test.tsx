import { screen, waitFor, within } from "@testing-library/react";
import { expect } from "vitest";
import { RepositoryTestingForm } from "@/components/repositories/RepositoryTestingForm";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import type { Repository, TestProfile } from "@/lib/types";

const repository: Repository = {
  id: "r1", name: "shop", git_url: "https://example.com/shop.git",
  default_branch: "main", default_template_id: null, git_credential_id: null,
};
const profile: TestProfile = {
  compose_files: ["compose.yml"], service: "app", commands: { unit: "sh /app/scripts/unittests.sh" },
  environment: {}, timeout_seconds: 900, report_paths: [],
};

test("автозаполнение сохраняется только после нажатия «Сохранить»", async ({ api }) => {
  api.respond("POST /repositories/test-profile/detect", profile);
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("button", { name: "Заполнить из репозитория" }));
  await expect.poll(() => (screen.getByLabelText("Команда") as HTMLInputElement).value).toBe(profile.commands.unit);
  expect(api.mutations()).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await expect.poll(() => api.mutations().length).toBe(2);
  expect(api.mutations()[1]).toMatchObject({
    method: "PATCH", path: "/repositories/r1", body: { test_profile: profile },
  });
});

test("автозаполнение сохраняет обнаруженный test-only профиль GitLab", async ({ api }) => {
  const gitlab = {
    project_id: 70, configuration_version: "test-only-v1.7.0",
    jobs: { preparation: [], unit: [], lint: [], integration: [] },
    test_only_jobs: { preparation: ["build:test"], unit: ["test:unit"], lint: ["lint"], integration: ["test:integration"] },
  };
  api.respond("POST /repositories/test-profile/detect", { ...profile, local_runner: "session", gitlab });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("button", { name: "Заполнить из репозитория" }));
  expect(await screen.findByLabelText("Project ID")).toHaveValue("70");
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  expect(screen.getByLabelText("Версия конфигурации проверки")).toHaveValue("test-only-v1.7.0");
  expect(api.mutations()).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ gitlab }) },
  })));
});

test("некорректные переменные не отправляются на сервер", async ({ api, toasts }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.type(screen.getByLabelText("Переменные окружения"), "BROKEN");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()).toEqual([]);
  expect(toasts.error).toHaveBeenCalledWith("Переменные задаются в формате ИМЯ=значение");
});

test("коды провала проверки сохраняются явно", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.type(screen.getByLabelText("Коды провала проверки"), "1, 2");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()[0]).toMatchObject({
    method: "PATCH", body: { test_profile: { failure_exit_codes: { unit: [1, 2] } } },
  });
});

test("системные коды нельзя объявить провалом теста", async ({ api, toasts }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.type(screen.getByLabelText("Коды провала проверки"), "127");
  await user.click(screen.getByRole("tab", { name: "Линтеры" }));
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(screen.getByRole("tab", { name: "Unit-тесты" })).toHaveAttribute("aria-selected", "true");
  expect(screen.getByLabelText("Коды провала проверки")).toHaveValue("127");
  expect(api.mutations()).toEqual([]);
  expect(toasts.error).toHaveBeenCalledWith("Коды провала проверки задаются числами от 1 до 124 через запятую");
});

test("lint по умолчанию без зависимостей, при необходимости их можно включить", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  expect(screen.getByRole("switch", { name: "Запускать зависимости Compose" })).toHaveAttribute("aria-checked", "true");
  await user.click(screen.getByRole("tab", { name: "Линтеры" }));
  const lint = screen.getByRole("switch", { name: "Запускать зависимости Compose" });
  expect(lint).toHaveAttribute("aria-checked", "false");
  await user.click(lint);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ start_dependencies: { lint: true } }) },
  })));
});

test("локальное окружение выбирается без адаптера репозитория", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  expect(screen.getByLabelText("Compose-файлы")).toBeVisible();
  expect(screen.queryByText("Адаптер shop-service")).not.toBeInTheDocument();
  await user.click(screen.getByRole("combobox", { name: "Локальное окружение" }));
  await user.click(screen.getByRole("option", { name: "Контейнер сессии Tracker" }));
  expect(screen.queryByLabelText("Compose-файлы")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Сервис выполнения")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Запускать зависимости Compose")).not.toBeInTheDocument();
  await user.click(screen.getByRole("switch", { name: "PostgreSQL" }));
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ local_runner: "session", services: ["postgres"], start_dependencies: {} }) },
  })));
});

test("оценка RAM + swap сохраняется отдельно от лимита контейнера", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  const input = screen.getByLabelText("Оценка памяти прогона: RAM + swap, МиБ");
  expect(input).toHaveValue(256);
  await user.clear(input);
  await user.type(input, "512");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({
    method: "PATCH", path: "/repositories/r1", body: { test_profile: expect.objectContaining({ memory_reservation_mb: 512 }) },
  }));
});

test("неверная оценка памяти не отправляется", async ({ api, toasts }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.clear(screen.getByLabelText("Оценка памяти прогона: RAM + swap, МиБ"));
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(toasts.error).toHaveBeenCalledWith("Оценка памяти должна быть целым числом от 128 до 1048576 МиБ");
  expect(api.mutations()).toHaveLength(0);
});

test("таймаут подготовки сохраняется независимо от команды", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.type(screen.getByLabelText("Таймаут подготовки, секунды"), "120");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()[0]).toMatchObject({
    body: { test_profile: { timeout_seconds: 900, preparation_timeout_seconds: 120 } },
  });
});

test("неверный таймаут подготовки не отправляется", async ({ api, toasts }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.type(screen.getByLabelText("Таймаут подготовки, секунды"), "0");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()).toHaveLength(0);
  expect(toasts.error).toHaveBeenCalledWith("Таймаут должен быть целым числом от 10 до 7200 секунд");
});

test("сохраняет бюджет завершения и многострочные обязательные переменные", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  const budget = screen.getByLabelText("Таймаут завершения, секунды");
  await user.clear(budget);
  await user.type(budget, "120");
  await user.type(screen.getByLabelText("Обязательные переменные окружения"), "TOKEN{Enter}SECRET");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({
      finalization_timeout_seconds: 120, required_environment: ["TOKEN", "SECRET"],
    }) },
  })));
});

test("настройки GitLab сохраняют явные соответствия jobs", async ({ api }) => {
  api.respond("POST /repositories/gitlab-project", { project_id: 33 });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  await waitFor(() => expect(screen.getByLabelText("Project ID")).toHaveValue("33"));
  expect(screen.getByLabelText("Project ID")).toHaveAttribute("readonly");
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  await user.type(screen.getByLabelText("Версия конфигурации проверки"), "test-only-v1.7.0");
  await user.click(screen.getByRole("tab", { name: "Обычные jobs" }));
  const unit = within(screen.getByRole("tabpanel", { name: "Обычные jobs" })).getByLabelText("Unit-тесты");
  await user.clear(unit);
  await user.type(unit, "backend-tests");
  await user.click(screen.getByRole("button", { name: /Сохранить/ }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: expect.objectContaining({ test_profile: expect.objectContaining({ gitlab: expect.objectContaining({ project_id: 33, jobs: expect.objectContaining({ unit: ["backend-tests"] }) }) }) }),
  })));
});

test("включение GitLab определяет Project ID через API и не угадывает версию", async ({ api, toasts }) => {
  api.respond("POST /repositories/gitlab-project", { project_id: 70 });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, name: "analytics-ingest-service" }} />);
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  await waitFor(() => expect(screen.getByLabelText("Project ID")).toHaveValue("70"));
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  expect(screen.getByLabelText("Версия конфигурации проверки")).toHaveValue("");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()).toEqual([{ method: "POST", path: "/repositories/gitlab-project", body: { git_url: repository.git_url, git_credential_id: null } }]);
  expect(toasts.error).toHaveBeenCalledWith("Укажите версию конфигурации GitLab");
});

test("обычные и test-only группы редактируются независимо", async ({ api }) => {
  api.respond("POST /repositories/gitlab-project", { project_id: 70 });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  await waitFor(() => expect(screen.getByLabelText("Project ID")).toHaveValue("70"));
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  await user.type(screen.getByLabelText("Версия конфигурации проверки"), "test-only-v1.7.0");
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  expect(within(screen.getByRole("tabpanel", { name: "TEST_ONLY" })).getAllByRole("textbox")).toHaveLength(5);
  expect(screen.queryByRole("tabpanel", { name: "Обычные jobs" })).not.toBeInTheDocument();
  await user.clear(within(screen.getByRole("tabpanel", { name: "TEST_ONLY" })).getByLabelText("Интеграционные тесты"));
  await user.click(screen.getByRole("tab", { name: "Обычные jobs" }));
  expect(within(screen.getByRole("tabpanel", { name: "Обычные jobs" })).getByLabelText("Интеграционные тесты")).toHaveValue("test:integration");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ gitlab: expect.objectContaining({
      jobs: expect.objectContaining({ integration: ["test:integration"] }),
      test_only_jobs: expect.objectContaining({ integration: [] }),
    }) }) },
  })));
});

test("повторное определение сохраняет ручной GitLab-профиль и отключённые группы", async ({ api }) => {
  const gitlab = {
    project_id: 33, configuration_version: "custom-v1",
    jobs: { preparation: [], unit: ["backend-tests"], lint: [], integration: [] },
    test_only_jobs: { preparation: ["build:test"], unit: ["unit-only"], lint: [], integration: [] },
  };
  const current = { ...profile, commands: { unit: "current command" }, gitlab };
  api.respond("POST /repositories/test-profile/detect", { ...profile, gitlab: { ...gitlab, project_id: 70 } });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: current }} />);
  await user.click(screen.getByRole("button", { name: "Заполнить из репозитория" }));
  await expect.poll(() => (screen.getByLabelText("Команда") as HTMLInputElement).value).toBe(profile.commands.unit);
  expect(screen.getByLabelText("Project ID")).toHaveValue("33");
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  expect(within(screen.getByRole("tabpanel", { name: "TEST_ONLY" })).getByLabelText("Интеграционные тесты")).toHaveValue("");
  expect(api.mutations()[0].body).toMatchObject({ detect_gitlab: false });
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ gitlab }) },
  })));
});

test("повторное определение не включает явно отключённый GitLab", async ({ api }) => {
  api.respond("POST /repositories/test-profile/detect", { ...profile, gitlab: {
    project_id: 70, configuration_version: "test-only-v1.7.0",
    jobs: { preparation: [], unit: [], lint: [], integration: [] },
  } });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: {
    ...profile, commands: { unit: "current command" }, gitlab: null,
  } }} />);
  await user.click(screen.getByRole("button", { name: "Заполнить из репозитория" }));
  await expect.poll(() => (screen.getByLabelText("Команда") as HTMLInputElement).value).toBe(profile.commands.unit);
  expect(screen.getByRole("switch", { name: "Использовать существующие runners" })).toHaveAttribute("aria-checked", "false");
  expect(api.mutations()[0].body).toMatchObject({ detect_gitlab: false });
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ gitlab: null }) },
  })));
});

test("локальный полный прогон сохраняется и не сбрасывается автозаполнением", async ({ api }) => {
  api.respond("POST /repositories/test-profile/detect", profile);
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("combobox", { name: "Полный прогон тестов" }));
  await user.click(screen.getByRole("option", { name: "Локально: TEST_ONLY отсутствует" }));
  await user.click(screen.getByRole("button", { name: "Заполнить из репозитория" }));
  await waitFor(() => expect(screen.getByLabelText("Команда")).toHaveValue(profile.commands.unit));
  expect(screen.getByRole("combobox", { name: "Полный прогон тестов" })).toHaveTextContent("Локально: TEST_ONLY отсутствует");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ full_runner: "local" }) },
  })));
});

test("ошибка определения Project ID позволяет повторить запрос без ручного ввода", async ({ api, toasts }) => {
  api.respond("POST /repositories/gitlab-project", { error: { status: 400, message: "Включите GitLab API" } });
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  await waitFor(() => expect(toasts.error).toHaveBeenCalled());
  expect(screen.getByLabelText("Project ID")).toHaveAttribute("readonly");
  api.respond("POST /repositories/gitlab-project", { project_id: 33 });
  await user.click(screen.getByRole("button", { name: "Определить автоматически" }));
  await waitFor(() => expect(screen.getByLabelText("Project ID")).toHaveValue("33"));
  await user.click(screen.getByRole("tab", { name: "TEST_ONLY" }));
  await user.type(screen.getByLabelText("Версия конфигурации проверки"), "custom-v1");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ gitlab: expect.objectContaining({ project_id: 33 }) }) },
  })));
});

test("поздний ответ определения Project ID не включает отключённый GitLab", async ({ api }) => {
  let resolveProject!: (value: { project_id: number }) => void;
  api.respond("POST /repositories/gitlab-project", () => new Promise(resolve => { resolveProject = resolve; }));
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  resolveProject({ project_id: 70 });
  await waitFor(() => expect(screen.getByRole("button", { name: "Сохранить" })).toBeEnabled());
  expect(screen.queryByLabelText("Project ID")).not.toBeInTheDocument();
  expect(screen.getByRole("switch", { name: "Использовать существующие runners" })).toHaveAttribute("aria-checked", "false");
});

test("настройки локальных проверок сохраняются независимо после переключения вкладок", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  for (const [tab, command, codes, dependencies] of [
    ["Линтеры", "run-lint", "1", true],
    ["Unit-тесты", "run-unit", "1, 2", false],
    ["Интеграционные тесты", "run-integration", "3", true],
  ] as const) {
    await user.click(screen.getByRole("tab", { name: tab }));
    const panel = within(screen.getByRole("tabpanel", { name: tab }));
    await user.clear(panel.getByLabelText("Команда"));
    await user.type(panel.getByLabelText("Команда"), command);
    await user.type(panel.getByLabelText("Коды провала проверки"), codes);
    const toggle = panel.getByRole("switch", { name: "Запускать зависимости Compose" });
    if (toggle.getAttribute("aria-checked") !== String(dependencies)) await user.click(toggle);
  }
  await user.click(screen.getByRole("tab", { name: "Линтеры" }));
  expect(screen.getByLabelText("Команда")).toHaveValue("run-lint");
  expect(screen.getByLabelText("Коды провала проверки")).toHaveValue("1");
  expect(screen.getByRole("switch", { name: "Запускать зависимости Compose" })).toHaveAttribute("aria-checked", "true");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({
      commands: { lint: "run-lint", unit: "run-unit", integration: "run-integration" },
      start_dependencies: { lint: true, unit: false },
      failure_exit_codes: { lint: [1], unit: [1, 2], integration: [3] },
    }) },
  })));
});


test("общий образ не предлагает несовместимый запуск Compose-зависимостей", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository,
    test_profile: { ...profile, local_runner: "session", start_dependencies: { unit: true } },
  }} />);
  for (const name of ["Unit-тесты", "Линтеры", "Интеграционные тесты"]) {
    await user.click(screen.getByRole("tab", { name }));
    expect(screen.queryByLabelText("Запускать зависимости Compose")).not.toBeInTheDocument();
  }
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()[0]).toMatchObject({ body: { test_profile: { local_runner: "session", start_dependencies: {} } } });
});

test("сохранение профиля сохраняет прежний запрет переиспользования сервисов", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository,
    test_profile: { ...profile, local_runner: "session", services: ["redis"], shared_services: false },
  }} />);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({
      local_runner: "session", services: ["redis"], shared_services: false,
    }) },
  })));
});
