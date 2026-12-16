import { screen } from "@testing-library/react";
import { expect } from "vitest";
import { DiskCleanupActions } from "@/components/monitoring/DiskCleanupActions";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

test("предпросмотр не запускает удаление, очистка требует подтверждения", async ({ api }) => {
  api.respond("POST /monitoring/disk/cleanup", { status: "success", sessions: { candidates: 1, removed_bytes: 1024 } });
  const { user } = renderWithProviders(<DiskCleanupActions />);
  await user.click(screen.getByRole("button", { name: "Предпросмотр очистки" }));
  await screen.findByText(/Технические файлы сессий/);
  expect(api.queriesOf("POST /monitoring/disk/cleanup")).toEqual([{ dry_run: "true" }]);
  await user.click(screen.getByRole("button", { name: "Очистить сейчас" }));
  expect(api.mutations()).toHaveLength(1);
  await user.click(screen.getByRole("button", { name: /^Очистить$/ }));
  expect(api.queriesOf("POST /monitoring/disk/cleanup")).toEqual([{ dry_run: "true" }, { dry_run: "false" }]);
});
