import { screen, waitFor } from "@testing-library/react";
import { describe, expect, vi } from "vitest";
import { DeployTelegramCard } from "@/components/admin/DeployTelegramCard";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const PATH = "/system-settings/deploy-telegram";
const SETTINGS = {
  enabled: false,
  waiting_enabled: true,
  channel: "-100123",
  token_set: true,
  templates: {
    start: "Начало {{RUN_NUMBER}}",
    waiting: "Ждём",
    success: "Успех",
    failure: "Ошибка",
  },
};

describe("Telegram: настройки деплоя", () => {
  test("секрет скрыт, новый токен очищается после сохранения", async ({
    api,
  }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {});
    api.respond(`PUT ${PATH}`, SETTINGS);
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const token = await screen.findByLabelText("Токен бота — сохранён");
    expect(token).toHaveValue("");
    expect(token).toHaveAttribute("type", "password");
    await user.type(token, "123:secret");
    await user.click(
      screen.getByRole("button", { name: "Сохранить Telegram" }),
    );
    await waitFor(() => expect(token).toHaveValue(""));
    expect(api.mutations()[0]?.body).toMatchObject({
      token: "123:secret",
      waiting_enabled: true,
    });
  });

  test("предпросмотр получает несохранённый шаблон, справка содержит переменные", async ({
    api,
  }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {
      RUN_NUMBER: ["Номер запуска", "1234", "Всегда"],
    });
    api.respond(`POST ${PATH}/preview`, {
      html: 'Запуск <a href="https://example.com">1234</a>',
    });
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const template = await screen.findByLabelText("Шаблон: Начало");
    await user.clear(template);
    await user.type(template, "Новый шаблон");
    await user.click(
      screen.getByRole("button", { name: "Предпросмотр: Начало" }),
    );
    expect(await screen.findByRole("link", { name: "1234" })).toHaveAttribute(
      "href",
      "https://example.com",
    );
    expect(api.mutations()[0]?.body).toEqual({ template: "Новый шаблон" });
    await user.click(screen.getByText("Переменные и формат шаблонов"));
    expect(screen.getByText("{{RUN_NUMBER}}")).toBeVisible();
  });
});

test("устаревший предпросмотр не отображается после правки шаблона", async ({
  api,
}) => {
  api.respond(`GET ${PATH}`, SETTINGS);
  api.respond(`GET ${PATH}/variables`, {});
  let complete!: (value: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    complete = resolve;
  });
  const originalFetch = window.fetch;
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).includes(`${PATH}/preview`)
      ? pending
      : originalFetch(input, init),
  );
  const { user } = renderWithProviders(<DeployTelegramCard />);
  const template = await screen.findByLabelText("Шаблон: Начало");
  await user.click(
    screen.getByRole("button", { name: "Предпросмотр: Начало" }),
  );
  await user.clear(template);
  await user.type(template, "Новое начало");
  complete(
    new Response(JSON.stringify({ html: "УСТАРЕВШИЙ ПРЕДПРОСМОТР" }), {
      headers: { "Content-Type": "application/json" },
    }),
  );
  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: "Предпросмотр: Начало" }),
    ).toBeEnabled(),
  );
  expect(screen.queryByText("УСТАРЕВШИЙ ПРЕДПРОСМОТР")).not.toBeInTheDocument();
});

test("во время сохранения поля формы заблокированы", async ({ api }) => {
  api.respond(`GET ${PATH}`, SETTINGS);
  api.respond(`GET ${PATH}/variables`, {});
  let complete!: (value: Response) => void;
  const pending = new Promise<Response>((resolve) => {
    complete = resolve;
  });
  const originalFetch = window.fetch;
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
    String(input).endsWith(PATH) && init?.method === "PUT"
      ? pending
      : originalFetch(input, init),
  );
  const { user } = renderWithProviders(<DeployTelegramCard />);
  const template = await screen.findByLabelText("Шаблон: Начало");
  await user.click(screen.getByRole("button", { name: "Сохранить Telegram" }));
  expect(template).toBeDisabled();
  expect(screen.getByLabelText("Токен бота — сохранён")).toBeDisabled();
  complete(
    new Response(JSON.stringify(SETTINGS), {
      headers: { "Content-Type": "application/json" },
    }),
  );
  await waitFor(() => expect(template).toBeEnabled());
});


describe("Проверка доставки Telegram", () => {
  test("отправляет текущий шаблон при выключенных уведомлениях", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {});
    api.respond(`POST ${PATH}/test`, { sent: true });
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const template = await screen.findByLabelText("Шаблон: Начало");
    await user.clear(template);
    await user.type(template, "Текущий текст");
    await user.click(screen.getByRole("button", { name: "Проверить: Начало" }));
    await waitFor(() => expect(toasts.success).toHaveBeenCalledWith("Тестовое сообщение отправлено в Telegram"));
    expect(api.mutations()).toHaveLength(1);
    expect(api.mutations()[0]?.body).toEqual({ template: "Текущий текст" });
  });

  test("просит сохранить изменённые доступы без отправки", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {});
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const channel = await screen.findByLabelText("Получатель");
    await user.clear(channel);
    await user.type(channel, "@different_channel");
    await user.click(screen.getByRole("button", { name: "Проверить: Начало" }));
    expect(api.mutations()).toHaveLength(0);
    expect(toasts.error).toHaveBeenCalledWith("Сначала сохраните токен и получателя");
  });

  test("показывает ошибку доставки", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {});
    api.respond(`POST ${PATH}/test`, { error: { status: 502, message: "Проверьте права бота" } });
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const button = await screen.findByRole("button", { name: "Проверить: Начало" });
    await user.click(button);
    await waitFor(() => expect(toasts.error).toHaveBeenCalledWith("Проверьте права бота"));
    expect(button).toBeEnabled();
  });

  test("просит сохранить новый токен без отправки", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {});
    const { user } = renderWithProviders(<DeployTelegramCard />);
    await user.type(await screen.findByLabelText("Токен бота — сохранён"), "new-token");
    await user.click(screen.getByRole("button", { name: "Проверить: Начало" }));
    expect(api.mutations()).toHaveLength(0);
    expect(toasts.error).toHaveBeenCalledWith("Сначала сохраните токен и получателя");
  });

  test("блокирует повторное нажатие до ответа", async ({ api }) => {
    api.respond(`GET ${PATH}`, SETTINGS);
    api.respond(`GET ${PATH}/variables`, {});
    let complete!: (value: { sent: boolean }) => void;
    const pending = new Promise<{ sent: boolean }>((resolve) => { complete = resolve; });
    api.respond(`POST ${PATH}/test`, () => pending);
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const button = await screen.findByRole("button", { name: "Проверить: Начало" });
    await user.click(button);
    expect(button).toBeDisabled();
    expect(screen.getByRole("button", { name: "Проверить: Ошибка" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Сохранить Telegram" })).toBeDisabled();
    complete({ sent: true });
    await waitFor(() => expect(button).toBeEnabled());
    expect(api.mutations()).toHaveLength(1);
  });
});


describe("Привязка бота", () => {
  const botSettings = {
    ...SETTINGS, channel: "@notify_bot", bot_username: "@notify_bot",
    bot_url: "https://t.me/notify_bot", binding_url: "https://t.me/notify_bot?start=tracker_once",
    linked: false, chat_username: null,
  };
  test("показывает ссылку со start и сохраняет правки шаблона при привязке", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, botSettings);
    api.respond(`GET ${PATH}/variables`, {});
    api.respond(`POST ${PATH}/binding/confirm`, { ...botSettings, linked: true, binding_url: null, chat_username: "tester" });
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const link = await screen.findByRole("link", { name: "Открыть бота" });
    expect(link).toHaveAttribute("href", botSettings.binding_url);
    const template = screen.getByLabelText("Шаблон: Начало");
    await user.clear(template);
    await user.type(template, "Несохранённые правки");
    await user.click(screen.getByRole("button", { name: "Проверить привязку" }));
    await screen.findByText("Личный чат привязан: @tester");
    expect(template).toHaveValue("Несохранённые правки");
    expect(toasts.success).toHaveBeenCalledWith("Личный чат привязан");
  });
  test("не отправляет тест до привязки и не открывает устаревшую ссылку при смене получателя", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, botSettings);
    api.respond(`GET ${PATH}/variables`, {});
    const { user } = renderWithProviders(<DeployTelegramCard />);
    await screen.findByRole("link", { name: "Открыть бота" });
    await user.click(screen.getByRole("button", { name: "Проверить: Начало" }));
    expect(api.mutations()).toHaveLength(0);
    expect(toasts.error).toHaveBeenCalledWith("Сначала привяжите личный чат к боту");
    await user.type(screen.getByLabelText("Получатель"), "changed");
    expect(screen.queryByRole("link", { name: "Открыть бота" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Проверить привязку" })).toBeDisabled();
  });
  test("открывает бота при истёкшей ссылке и создаёт новый код по кнопке", async ({ api }) => {
    const expired = { ...botSettings, binding_url: null };
    api.respond(`GET ${PATH}`, expired);
    api.respond(`GET ${PATH}/variables`, {});
    const renewed = { ...botSettings, binding_url: "https://t.me/notify_bot?start=tracker_new" };
    api.respond(`POST ${PATH}/binding/start`, renewed);
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const link = await screen.findByRole("link", { name: "Открыть бота" });
    expect(link).toHaveAttribute("href", expired.bot_url);
    expect(screen.getByRole("button", { name: "Проверить привязку" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Обновить ссылку" }));
    await waitFor(() => expect(link).toHaveAttribute("href", renewed.binding_url));
    expect(screen.getByRole("button", { name: "Проверить привязку" })).toBeEnabled();
    expect(api.mutations().map((request) => request.path)).toEqual([`${PATH}/binding/start`]);
  });
  test("новая ссылка не стирает правки и не отменяет действующий получатель", async ({ api }) => {
    const linked = { ...botSettings, linked: true, binding_url: null, chat_username: "tester" };
    api.respond(`GET ${PATH}`, linked);
    api.respond(`GET ${PATH}/variables`, {});
    api.respond(`POST ${PATH}/binding/start`, { ...linked, binding_url: "https://t.me/notify_bot?start=tracker_new" });
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const template = await screen.findByLabelText("Шаблон: Начало");
    await user.clear(template);
    await user.type(template, "Текущие правки");
    await user.click(screen.getByRole("button", { name: "Обновить ссылку" }));
    await waitFor(() => expect(screen.getByRole("link", { name: "Открыть бота" })).toHaveAttribute("href", "https://t.me/notify_bot?start=tracker_new"));
    expect(template).toHaveValue("Текущие правки");
    expect(screen.getByText("Личный чат привязан: @tester")).toBeInTheDocument();
  });
  test("ошибка обновления ссылки сохраняет прежнюю ссылку", async ({ api, toasts }) => {
    api.respond(`GET ${PATH}`, botSettings);
    api.respond(`GET ${PATH}/variables`, {});
    api.respond(`POST ${PATH}/binding/start`, { error: { status: 502, message: "Ошибка обновления" } });
    const { user } = renderWithProviders(<DeployTelegramCard />);
    const link = await screen.findByRole("link", { name: "Открыть бота" });
    await user.click(screen.getByRole("button", { name: "Обновить ссылку" }));
    await waitFor(() => expect(toasts.error).toHaveBeenCalledWith("Ошибка обновления"));
    expect(link).toHaveAttribute("href", botSettings.binding_url);
    expect(screen.getByRole("button", { name: "Обновить ссылку" })).toBeEnabled();
  });

});
