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
    const channel = await screen.findByLabelText("Канал получателя");
    await user.clear(channel);
    await user.type(channel, "@different_channel");
    await user.click(screen.getByRole("button", { name: "Проверить: Начало" }));
    expect(api.mutations()).toHaveLength(0);
    expect(toasts.error).toHaveBeenCalledWith("Сначала сохраните изменения токена бота и канала получателя");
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
    expect(toasts.error).toHaveBeenCalledWith("Сначала сохраните изменения токена бота и канала получателя");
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
