import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect } from "vitest";
import { SystemSettingsPanel } from "@/components/admin/SystemSettingsPanel";
import type { MockedApi } from "@/test/apiMock";
import { makeBackupSettings, makeSystemSettings } from "@/test/factories";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const SETTINGS = makeSystemSettings();

async function renderPanel(api: MockedApi) {
  api.respond("GET /system-settings/deploy-telegram", {
    enabled: false, waiting_enabled: true, channel: null, token_set: false,
    templates: { start: "Начало", waiting: "Ожидание", success: "Успех", failure: "Ошибка" },
  });
  api.respond("GET /system-settings/deploy-telegram/variables", {});
  api.respond("GET /system-settings", SETTINGS);
  api.respond("GET /system-settings/integrations", { jira_url: null });
  api.respond("GET /system-settings/backup", makeBackupSettings());
  const view = renderWithProviders(<SystemSettingsPanel />);
  await screen.findByLabelText("Начало");
  return view;
}

/** Поле `type="time"` в jsdom не принимает ввод с клавиатуры — значение задаётся событием. */
/** Кнопка формы настроек — у карточки интеграций своя «Сохранить». */
function saveButton() {
  const form = screen.getByLabelText("Начало").closest("form");
  if (!form) throw new Error("форма настроек не найдена");
  return within(form).getByRole("button", { name: "Сохранить" });
}

function setTime(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

describe("SystemSettingsPanel: ночное окно", () => {
  test.for([
    { start: "01:40", end: "06:00", saved: { night_window_start: "01:40:00", night_window_end: "06:00:00" } },
    { start: "23:30", end: "05:00", saved: { night_window_start: "23:30:00", night_window_end: "05:00:00" } },
  ])("$start–$end сохраняется вместе с настройками", async ({ start, end, saved }, { api }) => {
    const { user } = await renderPanel(api);

    setTime("Начало", start);
    setTime("Конец", end);
    await user.click(saveButton());

    expect(api.mutations()).toEqual([{ method: "PUT", path: "/system-settings", body: { ...SETTINGS, ...saved } }]);
  });

  test("начало и конец совпадают — сохранить нельзя", async ({ api }) => {
    await renderPanel(api);

    setTime("Начало", "07:00");

    expect(screen.getByText("Начало и конец окна должны различаться")).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
  });
});

describe("SystemSettingsPanel: начало дня", () => {
  test("сохраняется вместе с настройками", async ({ api }) => {
    const { user } = await renderPanel(api);

    setTime("Начало дня", "09:30");
    await user.click(saveButton());

    expect(api.mutations()).toEqual([
      { method: "PUT", path: "/system-settings", body: { ...SETTINGS, day_start_time: "09:30:00" } },
    ]);
  });
});

describe("SystemSettingsPanel: хранение данных", () => {
  test.for([
    { input: "60", saved: 60, hint: "Записи журнала старше срока удаляются раз в день" },
    { input: "0", saved: 0, hint: "Журнал хранится бессрочно." },
  ])("срок журнала «$input» → $saved", async ({ input, saved, hint }, { api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Журнал приложения, дн.");

    await user.clear(field);
    await user.type(field, input);
    await user.click(saveButton());

    expect(screen.getByText(new RegExp(hint))).toBeInTheDocument();
    expect(api.mutations()).toEqual([
      { method: "PUT", path: "/system-settings", body: { ...SETTINGS, app_logs_retention_days: saved } },
    ]);
  });

  test.for(["", "2.5", "3651"])("срок журнала «%s» не сохраняется", async (input, { api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Журнал приложения, дн.");

    await user.clear(field);
    if (input) await user.type(field, input);

    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Целое число от 0 до 3650")).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
    expect(api.mutations()).toEqual([]);
  });
});

describe("SystemSettingsPanel: порог недельного лимита", () => {
  test("по умолчанию 98 и сохраняется вместе с настройками", async ({ api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Порог недельного лимита, %");
    expect(field).toHaveValue(98);

    await user.clear(field);
    await user.type(field, "90");
    await user.click(saveButton());

    expect(api.mutations()).toEqual([
      { method: "PUT", path: "/system-settings", body: { ...SETTINGS, llm_switch_threshold_week_pct: 90 } },
    ]);
  });

  test.for(["", "0", "101", "97.5"])("порог «%s» не сохраняется", async (input, { api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Порог недельного лимита, %");

    await user.clear(field);
    if (input) await user.type(field, input);

    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Целое число от 1 до 100")).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
    expect(api.mutations()).toEqual([]);
  });
});

describe("SystemSettingsPanel: минимум контекста для сжатия", () => {
  test("по умолчанию 12000 и сохраняется вместе с настройками", async ({ api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Минимум контекста для сжатия, симв.");
    expect(field).toHaveValue(12000);

    await user.clear(field);
    await user.type(field, "0");
    await user.click(saveButton());

    expect(api.mutations()).toEqual([
      { method: "PUT", path: "/system-settings", body: { ...SETTINGS, llm_compact_min_context_chars: 0 } },
    ]);
  });

  test.for(["", "-1", "2.5", "10000001"])("минимум «%s» не сохраняется", async (input, { api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Минимум контекста для сжатия, симв.");

    await user.clear(field);
    if (input) await user.type(field, input);

    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByText("Целое число от 0 до 10000000")).toBeInTheDocument();
    expect(saveButton()).toBeDisabled();
    expect(api.mutations()).toEqual([]);
  });
});

describe("SystemSettingsPanel: скрытые чаты", () => {
  test("сохраняет сроки личных чатов и тредов", async ({ api }) => {
    const { user } = await renderPanel(api);
    fireEvent.change(screen.getByLabelText("История скрытых личных чатов, дн."), { target: { value: "7" } });
    fireEvent.change(screen.getByLabelText("Удаление скрытых тредов через, дн."), { target: { value: "21" } });
    await user.click(saveButton());
    expect(api.mutations()).toEqual([{
      method: "PUT", path: "/system-settings",
      body: { ...SETTINGS, chat_hidden_direct_retention_days: 7, chat_hidden_thread_retention_days: 21 },
    }]);
  });
  test.for(["", "0", "-1", "1.5", "3651"])("недопустимый срок %s запрещает сохранение", async (value, { api }) => {
    await renderPanel(api);
    fireEvent.change(screen.getByLabelText("История скрытых личных чатов, дн."), { target: { value } });
    expect(saveButton()).toBeDisabled();
  });
});

describe("SystemSettingsPanel: тестовая подсистема", () => {
  test("сохраняет бюджет, параллельность и срок кэша", async ({ api }) => {
    const { user } = await renderPanel(api);
    expect(screen.getByLabelText("Бюджет допуска тестов: RAM + swap, МиБ")).toHaveValue(3072);
    fireEvent.change(screen.getByLabelText("Бюджет допуска тестов: RAM + swap, МиБ"), { target: { value: "4096" } });
    fireEvent.change(screen.getByLabelText("Максимум параллельных прогонов"), { target: { value: "2" } });
    fireEvent.change(screen.getByLabelText("Хранение неиспользуемого кэша сборок, ч"), { target: { value: "12" } });
    await user.click(saveButton());
    expect(api.mutations()[0]?.body).toMatchObject({
      test_memory_budget_mb: 4096, test_max_parallel_runs: 2, test_build_cache_ttl_hours: 12,
    });
  });

  test.for([
    ["Бюджет допуска тестов: RAM + swap, МиБ", ""],
    ["Максимум параллельных прогонов", "4"],
    ["Хранение неиспользуемого кэша сборок, ч", "0"],
  ])("отклоняет недопустимое значение %s", async ([label, value], { api }) => {
    await renderPanel(api);
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
    expect(saveButton()).toBeDisabled();
    expect(api.mutations()).toEqual([]);
  });
});


describe("SystemSettingsPanel: диск", () => {
  test("не сохраняет пересекающиеся пороги", async ({ api }) => {
    const { user } = await renderPanel(api);
    fireEvent.change(screen.getByLabelText("Аварийный остаток, ГиБ"), { target: { value: "6" } });
    await user.click(saveButton());
    expect(api.mutations()).toEqual([]);
    expect(screen.getByRole("alert")).toHaveTextContent("Пороги");
  });
  test("сохраняет технический срок отдельно от истории", async ({ api }) => {
    const { user } = await renderPanel(api);
    fireEvent.change(screen.getByLabelText("Хранение сессии неактивного чата, дней"), { target: { value: "3" } });
    await user.click(saveButton());
    expect(api.mutations()[0].body).toMatchObject({ chat_session_retention_days: 3, chat_history_retention_days: 180 });
  });
});

describe("SystemSettingsPanel: срок логов проверок", () => {
  test.for([48, 24, 0, 8760])("сохраняет срок %s часов", async (hours, { api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Логи проверок после завершения задачи, ч");
    expect(field).toHaveValue(48);
    await user.clear(field);
    await user.type(field, String(hours));
    await user.click(saveButton());
    expect(api.mutations()).toEqual([
      { method: "PUT", path: "/system-settings", body: { ...SETTINGS, test_logs_retention_hours: hours } },
    ]);
  });
  test.for(["", "-1", "1.5", "8761"])("отклоняет срок «%s»", async (input, { api }) => {
    const { user } = await renderPanel(api);
    const field = screen.getByLabelText("Логи проверок после завершения задачи, ч");
    await user.clear(field);
    if (input) await user.type(field, input);
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(saveButton()).toBeDisabled();
    await user.click(saveButton());
    expect(api.mutations()).toEqual([]);
  });
});
