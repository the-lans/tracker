import { screen } from "@testing-library/react";
import { expect } from "vitest";
import { GitIdentityCard } from "./GitIdentityCard";
import { test } from "@/test/fixtures";
import { makeUser } from "@/test/factories";
import { renderWithProviders } from "@/test/renderWithProviders";

test("сохраняет имя/email аккаунта и позволяет сбросить оба поля", async ({ api, toasts }) => {
  const profile = makeUser();
  api.respond("GET /profile", profile);
  api.respond("PUT /profile/git-identity", (body: unknown) => ({ ...profile, ...(body as object) }));
  const { user } = renderWithProviders(<GitIdentityCard />);
  const name = await screen.findByRole("textbox", { name: "Имя автора Git" });
  const email = screen.getByRole("textbox", { name: "Email автора Git" });
  await user.type(name, "Ilya Vishinsky");
  expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();
  await user.type(email, "thelans@apexplay.games");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await expect.poll(() => toasts.success.mock.calls.length).toBe(1);
  expect(api.mutations().at(-1)?.body).toEqual({ git_user_name: "Ilya Vishinsky", git_user_email: "thelans@apexplay.games" });
  await user.clear(name);
  await user.clear(email);
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await expect.poll(() => toasts.success.mock.calls.length).toBe(2);
  expect(api.mutations().at(-1)?.body).toEqual({ git_user_name: null, git_user_email: null });
});

test("загружает сохранённые поля и сохраняет ввод при ошибке", async ({ api, toasts }) => {
  api.respond("GET /profile", makeUser({ git_user_name: "Old Name", git_user_email: "old@example.com" }));
  api.respond("PUT /profile/git-identity", { error: { status: 503, message: "Ошибка сохранения" } });
  const { user } = renderWithProviders(<GitIdentityCard />);
  const name = await screen.findByDisplayValue("Old Name");
  await user.clear(name);
  await user.type(name, "New Name");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await expect.poll(() => toasts.error.mock.calls.length).toBe(1);
  expect(name).toHaveValue("New Name");
  expect(screen.getByDisplayValue("old@example.com")).toBeInTheDocument();
});

test("не сохраняет недопустимый email", async ({ api }) => {
  api.respond("GET /profile", makeUser());
  const { user } = renderWithProviders(<GitIdentityCard />);
  await user.type(await screen.findByRole("textbox", { name: "Имя автора Git" }), "Name");
  await user.type(screen.getByRole("textbox", { name: "Email автора Git" }), "invalid");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(api.mutations()).toEqual([]);
});
