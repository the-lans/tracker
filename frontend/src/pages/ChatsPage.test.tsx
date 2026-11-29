import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";
import { ChatsPage } from "@/pages/ChatsPage";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const chat = {
  id: "c1", title: "Обсуждение", draft: "Старый ответ", slack_team_id: "T1",
  generation_status: "idle", generation_error: null, generation_next_attempt_at: null,
  delivery_status: null, delivery_error: null, repository_versions: [],
};

test("показывает историю, недоступное вложение и сохраняет черновик", async ({ api }) => {
  api.respond("GET /chats", [chat]);
  api.respond("GET /chats/c1", chat);
  api.respond("GET /chats/c1/outputs", [{ path: "output/result.txt", name: "result.txt" }]);
  api.respond("GET /chats/c1/messages", [{ id: "m1", author: "U2", content: "Вопрос",
    attachments: [{ id: "f1", name: "a.txt", status: "expired", error: "Срок хранения файла истёк" }] }]);
  api.respond("PUT /chats/c1/draft", { ...chat, draft: "Новый ответ" });
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(await screen.findByText(/Срок хранения файла истёк/)).toBeVisible();
  expect(screen.getByRole("link", { name: "result.txt" })).toHaveAttribute("href", "/api/chats/c1/files?path=output%2Fresult.txt");
  const draft = screen.getByLabelText("Черновик ответа");
  await user.clear(draft);
  await user.type(draft, "Новый ответ");
  await user.click(screen.getByRole("button", { name: "Сохранить черновик" }));
  await waitFor(() => expect(api.mutations()).toContainEqual({ method: "PUT", path: "/chats/c1/draft", body: { draft: "Новый ответ" } }));
});

test("не позволяет повторить отправку с неизвестным результатом", async ({ api }) => {
  const uncertain = { ...chat, delivery_status: "unknown" };
  api.respond("GET /chats", [uncertain]);
  api.respond("GET /chats/c1", uncertain);
  api.respond("GET /chats/c1/messages", []);
  const { user } = renderWithProviders(<ChatsPage />);
  await user.click(await screen.findByRole("button", { name: "Обсуждение" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Результат предыдущей отправки неизвестен");
  expect(screen.getByRole("button", { name: "Отправить в Slack" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Сообщение отправлено" })).toBeEnabled();
});
