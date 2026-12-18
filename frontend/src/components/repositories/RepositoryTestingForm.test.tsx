import { screen, waitFor } from "@testing-library/react";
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
  await expect.poll(() => (screen.getByLabelText("Unit-тесты") as HTMLInputElement).value).toBe(profile.commands.unit);
  expect(api.mutations()).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await expect.poll(() => api.mutations().length).toBe(2);
  expect(api.mutations()[1]).toMatchObject({
    method: "PATCH", path: "/repositories/r1", body: { test_profile: profile },
  });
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
  await user.type(screen.getByLabelText("Unit-тесты: коды провала проверки"), "1, 2");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()[0]).toMatchObject({
    method: "PATCH", body: { test_profile: { failure_exit_codes: { unit: [1, 2] } } },
  });
});

test("системные коды нельзя объявить провалом теста", async ({ api, toasts }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.type(screen.getByLabelText("Unit-тесты: коды провала проверки"), "127");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()).toEqual([]);
  expect(toasts.error).toHaveBeenCalledWith("Коды провала проверки задаются числами от 1 до 124 через запятую");
});

test("lint по умолчанию без зависимостей, при необходимости их можно включить", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  const lint = screen.getByRole("switch", { name: "Линтеры: запускать зависимости Compose" });
  expect(lint).toHaveAttribute("aria-checked", "false");
  expect(screen.getByRole("switch", { name: "Unit-тесты: запускать зависимости Compose" })).toHaveAttribute("aria-checked", "true");
  await user.click(lint);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ start_dependencies: { lint: true } }) },
  })));
});

test("адаптер пула включается только явным выбором", async ({ api }) => {
  const { user } = renderWithProviders(<RepositoryTestingForm repository={{ ...repository, test_profile: profile }} />);
  await user.click(screen.getByRole("combobox", { name: "Переиспользование тестовых сервисов" }));
  await user.click(screen.getByRole("option", { name: "Адаптер shop-service" }));
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: { test_profile: expect.objectContaining({ pool_adapter: "shop-service", shared_services: true }) },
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
  const { user } = renderWithProviders(<RepositoryTestingForm repository={repository} />);
  await user.click(screen.getByRole("switch", { name: "Использовать существующие runners" }));
  const project = screen.getByLabelText("Project ID");
  await user.clear(project);
  await user.type(project, "33");
  const unit = screen.getByLabelText("Jobs: Unit-тесты");
  await user.clear(unit);
  await user.type(unit, "backend-tests");
  await user.click(screen.getByRole("button", { name: /Сохранить/ }));
  await waitFor(() => expect(api.mutations()).toContainEqual(expect.objectContaining({
    method: "PATCH", body: expect.objectContaining({ test_profile: expect.objectContaining({ gitlab: expect.objectContaining({ project_id: 33, jobs: expect.objectContaining({ unit: ["backend-tests"] }) }) }) }),
  })));
});
