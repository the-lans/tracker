import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { ChatResponseFiles, ChatUploadButton, DraftAttachButton, SelectedChatFiles } from "./ChatFiles";

test("файлы ответа свёрнуты, скрепка доступна снаружи списка", async () => {
  const { user } = renderWithProviders(<ChatResponseFiles chatId="c1" files={[{ path: "output/report.txt", name: "report.txt" }]} disabled={false} />);
  expect(screen.getByText("Файлы ответа (1)").closest("details")).not.toHaveAttribute("open");
  expect(screen.getByRole("button", { name: "Загрузить файл в «Файлы ответа»" })).toBeVisible();
  await user.click(screen.getByText("Файлы ответа (1)"));
  expect(screen.getByRole("link", { name: "report.txt" })).toBeVisible();
});

test("черновик выбирает внутренний файл, но не отправляет сообщение", async ({ api }) => {
  api.respond("POST /chats/c1/attachments", { draft_attachments: ["output/report.txt"] });
  const { user } = renderWithProviders(<DraftAttachButton chatId="c1" files={[{ path: "output/report.txt", name: "report.txt" }]} selected={[]} disabled={false} />);
  await user.click(screen.getByRole("button", { name: "Прикрепить файлы к черновику" }));
  await user.click(screen.getByRole("checkbox", { name: "report.txt" }));
  await waitFor(() => expect(api.mutations()).toEqual([{ method: "POST", path: "/chats/c1/attachments", body: { target: "draft", paths: ["output/report.txt"], remove: false } }]));
});

test("скрепка промпта загружает локальный файл в его чат", async ({ api }) => {
  api.respond("POST /chats/c1/files", { path: "output/uploads/id/input.txt", name: "input.txt" });
  const { user } = renderWithProviders(<ChatUploadButton chatId="c1" prompt />);
  await user.upload(screen.getByLabelText("Прикрепить файл к промпту — выбор файла", { selector: "input" }), new File(["input"], "input.txt"));
  await waitFor(() => expect(api.mutations()).toHaveLength(1));
  expect(api.mutations()[0].path).toBe("/chats/c1/files");
  expect(api.queriesOf("POST /chats/c1/files")).toEqual([{ attach_to_prompt: "true" }]);
});

test("удаление вложения меняет только выбор файла", async ({ api }) => {
  api.respond("POST /chats/c1/attachments", { draft_attachments: [] });
  const { user } = renderWithProviders(<SelectedChatFiles chatId="c1" target="draft" paths={["output/report.txt"]} disabled={false} />);
  await user.click(screen.getByRole("button", { name: "Убрать report.txt из черновика" }));
  await waitFor(() => expect(api.mutations()[0]).toEqual({ method: "POST", path: "/chats/c1/attachments", body: { target: "draft", paths: ["output/report.txt"], remove: true } }));
});
