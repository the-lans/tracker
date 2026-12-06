import { screen } from "@testing-library/react";
import { expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { SlackExclusions } from "./SlackExclusions";

test("выбирает исключённые разговоры по именам и сохраняет ID", async ({ api }) => {
  api.respond("GET /profile/slack/conversations", [{ id: "D1", name: "Deploy Bot" }, { id: "C1", name: "#backend" }]);
  api.respond("PUT /profile/slack/exclusions", {});
  const { user } = renderWithProviders(<SlackExclusions selected={["D1"]} />);
  expect(await screen.findByRole("checkbox", { name: "Deploy Bot" })).toBeChecked();
  await user.click(screen.getByRole("checkbox", { name: "#backend" }));
  await user.click(screen.getByRole("button", { name: "Сохранить исключения" }));
  await expect.poll(() => api.mutations()[0]?.body).toEqual({ channel_ids: ["D1", "C1"] });
});

test("поиск не теряет выбранные разговоры", async ({ api }) => {
  api.respond("GET /profile/slack/conversations", [{ id: "D1", name: "Deploy Bot" }, { id: "C1", name: "#backend" }]);
  api.respond("PUT /profile/slack/exclusions", {});
  const { user } = renderWithProviders(<SlackExclusions selected={["D1"]} />);
  await screen.findByRole("checkbox", { name: "#backend" });
  await user.type(screen.getByRole("textbox", { name: "Поиск исключаемых чатов" }), "backend");
  expect(screen.queryByRole("checkbox", { name: "Deploy Bot" })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: "#backend" }));
  await user.click(screen.getByRole("button", { name: "Очистить поиск" }));
  expect(screen.getByRole("checkbox", { name: "Deploy Bot" })).toBeChecked();
  await user.click(screen.getByRole("button", { name: "Сохранить исключения" }));
  await expect.poll(() => api.mutations()[0]?.body).toEqual({ channel_ids: ["D1", "C1"] });
});
