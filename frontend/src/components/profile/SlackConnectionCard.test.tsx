import { screen } from "@testing-library/react";
import { expect } from "vitest";
import { SlackConnectionCard } from "@/components/profile/SlackConnectionCard";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const disconnected = { connected: false, personal_credentials: false, slack_user_id: null, team_id: null, sync_error: null };
const connected = { ...disconnected, connected: true, personal_credentials: true, slack_user_id: "U1", team_id: "T1" };

test("личное подключение требует секреты и очищает их после сохранения", async ({ api }) => {
  api.respond("GET /profile/slack", disconnected);
  api.respond("PUT /profile/slack", connected);
  const { user } = renderWithProviders(<SlackConnectionCard />);
  await user.type(await screen.findByLabelText("Slack User ID"), "U1");
  await user.click(screen.getByRole("button", { name: "Сохранить и подключить Slack" }));
  expect(api.mutations()).toEqual([]);
  await user.type(screen.getByLabelText("User OAuth Token"), "own-token");
  await user.type(screen.getByLabelText("Signing Secret"), "own-secret");
  await user.click(screen.getByRole("button", { name: "Сохранить и подключить Slack" }));
  await expect.poll(() => api.mutations()[0]?.body).toEqual({
    slack_user_id: "U1", token: "own-token", signing_secret: "own-secret",
  });
  await expect.poll(() => screen.getByLabelText("User OAuth Token")).toHaveValue("");
  expect(screen.getByLabelText("Signing Secret")).toHaveValue("");
});

test("редактирование сохраняет прежние секреты, отключение очищает форму", async ({ api }) => {
  api.respond("GET /profile/slack", connected);
  api.respond("PUT /profile/slack", connected);
  api.respond("DELETE /profile/slack", disconnected);
  const { user } = renderWithProviders(<SlackConnectionCard />);
  await user.click(await screen.findByRole("button", { name: "Сохранить и подключить Slack" }));
  await expect.poll(() => api.mutations()[0]?.body).toEqual({ slack_user_id: "U1", token: null, signing_secret: null });
  await user.click(screen.getByRole("button", { name: "Удалить U1" }));
  await user.click(screen.getByRole("button", { name: /^Удалить$/ }));
  await expect.poll(() => screen.getByLabelText("Slack User ID")).toHaveValue("");
});


test("показывает имя и аватар подключённого аккаунта Slack", async ({ api }) => {
  api.respond("GET /profile/slack", { ...connected, display_name: "Мой ник", avatar_url: "https://avatars.slack-edge.com/me.png" });
  const { container } = renderWithProviders(<SlackConnectionCard />);
  expect(await screen.findByText("Мой ник")).toBeVisible();
  expect(container.querySelector("img")).toHaveAttribute("src", "https://avatars.slack-edge.com/me.png");
});


test("показывает неполные права и предупреждение синхронизации, повторяет ошибки", async ({ api }) => {
  api.respond("GET /profile/slack", {
    ...connected, scopes_checked: true, missing_scopes: ["users:read", "reactions:read"],
    sync_warning: "Недоступен один диалог\nD1: Диалог не найден или недоступен (channel_not_found)", failed_events: 2,
  });
  api.respond("POST /profile/slack/retry", { ...connected, scopes_checked: true, failed_events: 0 });
  const { user } = renderWithProviders(<SlackConnectionCard />);
  expect(await screen.findByText("Недостаточно прав")).toBeVisible();
  expect(screen.getByText(/Не хватает разрешений: users:read, reactions:read/)).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("Недоступен один диалог");
  expect(screen.getByRole("status")).toHaveTextContent("D1:");
  expect(screen.getByRole("status")).toHaveTextContent("channel_not_found");
  expect(screen.getByRole("status")).toHaveClass("whitespace-pre-wrap");
  await user.click(screen.getByRole("button", { name: "Повторить обработку" }));
  await expect.poll(() => screen.queryByText("Ошибочных событий: 2")).toBeNull();
  expect(api.mutations()[0]?.path).toBe("/profile/slack/retry");
});

test("не выдаёт неизвестные права за проверенные", async ({ api }) => {
  api.respond("GET /profile/slack", { ...connected, scopes_checked: false });
  renderWithProviders(<SlackConnectionCard />);
  expect(await screen.findByText("Права не проверены")).toBeVisible();
  expect(screen.queryByText("Права проверены")).toBeNull();
});
