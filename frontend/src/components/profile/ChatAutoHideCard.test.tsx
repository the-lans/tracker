import { screen, fireEvent } from "@testing-library/react";
import { expect } from "vitest";
import { ChatAutoHideCard } from "./ChatAutoHideCard";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { makeUser } from "@/test/factories";

test("сохраняет личный срок и отключает автоскрытие", async ({ api, toasts }) => {
  const profile = makeUser();
  api.respond("GET /profile", profile);
  api.respond("PUT /profile/chat-auto-hide", (body: unknown) => ({
    ...profile, chat_auto_hide_days: (body as { days: number }).days,
  }));
  const { user } = renderWithProviders(<ChatAutoHideCard />);
  const input = await screen.findByRole("spinbutton", { name: "Дней без сообщений" });
  expect(input).toHaveValue(14);
  for (const days of [30, 0]) {
    fireEvent.change(input, { target: { value: String(days) } });
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    await expect.poll(() => api.mutations().at(-1)?.body).toEqual({ days });
    await expect.poll(() => toasts.success.mock.calls.length).toBe(days === 30 ? 1 : 2);
    expect(input).toHaveValue(days);
  }
});

test("не отправляет пустой, дробный или недопустимый срок", async ({ api }) => {
  api.respond("GET /profile", makeUser());
  const { user } = renderWithProviders(<ChatAutoHideCard />);
  const input = await screen.findByRole("spinbutton", { name: "Дней без сообщений" });
  for (const value of ["", "-1", "1.5", "3651"]) {
    fireEvent.change(input, { target: { value } });
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
  }
  expect(api.mutations()).toEqual([]);
});

test("сбой сохранения не стирает введённый срок", async ({ api, toasts }) => {
  api.respond("GET /profile", makeUser());
  api.respond("PUT /profile/chat-auto-hide", { error: { status: 503, message: "Сервис временно недоступен" } });
  const { user } = renderWithProviders(<ChatAutoHideCard />);
  const input = await screen.findByRole("spinbutton", { name: "Дней без сообщений" });
  fireEvent.change(input, { target: { value: "28" } });
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await expect.poll(() => toasts.error.mock.calls.length).toBe(1);
  expect(input).toHaveValue(28);
  expect(screen.getByRole("button", { name: "Сохранить" })).toBeEnabled();
});
