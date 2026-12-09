import { screen, within } from "@testing-library/react";
import { expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { ChatActivity } from "./ChatActivity";
import { ChatActivityHistory } from "./ChatActivityHistory";

const page = {
  node_log_id: "g1", node_status: "running", state: "available", truncated: false,
  last_sequence: 1, next_after: 1, has_more: false,
  events: [{sequence: 1, event_id: "read", kind: "tool_start", summary: "Read", status: "running", details: "Содержимое операции", timestamp: "2026-12-06T10:00:00Z"}],
};

test("активность чата использует общее свёрнутое дерево", async ({ api }) => {
  api.respond("GET /chats/c1/activity/g1", page);
  const { user, rerender } = renderWithProviders(<ChatActivity chatId="c1" generationId="g1" active />);
  const summary = await screen.findByText(/Чтение файла/, { selector: "summary" });
  expect(screen.queryByText("Содержимое операции")).toBeNull();
  await user.click(screen.getByText("Действия агента"));
  await user.click(summary);
  expect(screen.getByText("Содержимое операции")).toBeVisible();
  rerender(<ChatActivity chatId="c1" generationId="g1" />);
  expect(screen.queryByRole("region", { name: "Активность агента" })).toBeNull();
});

test("история активности черновика открывается в боковом окне", async ({ api }) => {
  api.respond("GET /chats/c1/activity/g1", { ...page, node_status: "success" });
  const { user } = renderWithProviders(<ChatActivityHistory chatId="c1" generationId="g1" />);
  await user.click(screen.getByRole("button", { name: "Активность последнего ответа" }));
  const dialog = screen.getByRole("dialog");
  await user.click(await within(dialog).findByText("Действия агента"));
  expect(await within(dialog).findByText(/Чтение файла/, { selector: "summary" })).toBeVisible();
  expect(within(dialog).queryByText("Вывода нет")).toBeNull();
});


test("история остановленного чата показывает остановку", async ({ api }) => {
  api.respond("GET /chats/c1/activity/g1", { ...page, node_status: "stopped" });
  renderWithProviders(<ChatActivity chatId="c1" generationId="g1" history />);
  expect(await screen.findByText(/Выполнение остановлено/)).toBeVisible();
  expect(screen.queryByText("Выполняется…")).not.toBeInTheDocument();
});
