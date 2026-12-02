import { screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { AgentPromptsPanel } from "./AgentPromptsPanel";
import { api } from "@/lib/apiClient";
import { ApiError } from "@/lib/apiClient";
import { renderWithProviders } from "@/test/renderWithProviders";
import type { AgentPrompt } from "@/hooks/useAgentPrompts";

const original: AgentPrompt = {
  key: "message.summary_request", title: "Запрос пересказа", description: "Контекст для дочерней задачи",
  kind: "message", text: "Перескажи {child_code}", default_text: "Перескажи {child_code}",
  variables: { child_code: "Код дочерней задачи" }, overridden: false, revision: 0, updated_at: null,
};

afterEach(() => vi.restoreAllMocks());

beforeEach(() => {
  vi.spyOn(api, "get").mockResolvedValue([original]);
});

test("карточка открывается, показывает переменные и сохраняет второй слой", async () => {
  const put = vi.spyOn(api, "put").mockResolvedValue({ ...original, overridden: true, revision: 1 });
  const { user } = renderWithProviders(<AgentPromptsPanel />);
  await user.click(await screen.findByRole("button", { name: /Запрос пересказа/ }));
  expect(screen.getByText("Переменные шаблона")).toBeInTheDocument();
  expect(screen.getByText(/Код дочерней задачи/)).toBeInTheDocument();
  const editor = screen.getByRole("textbox", { name: "Текст сообщения" });
  await user.clear(editor);
  await user.paste("Новая инструкция {child_code}");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(put).toHaveBeenCalledWith("/agent-prompts/message.summary_request", {
    text: "Новая инструкция {child_code}", revision: 0,
  }));
  await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
});

test("сброс переопределения возвращает исходный текст", async () => {
  vi.mocked(api.get).mockResolvedValue([{ ...original, text: "Override {child_code}", overridden: true, revision: 3 }]);
  const reset = vi.spyOn(api, "delete").mockResolvedValue(original);
  const { user } = renderWithProviders(<AgentPromptsPanel />);
  await user.click(await screen.findByRole("button", { name: /Запрос пересказа/ }));
  await user.click(screen.getByRole("button", { name: "Вернуть исходный текст" }));
  await waitFor(() => expect(reset).toHaveBeenCalledWith("/agent-prompts/message.summary_request?revision=3"));
});

test("ошибка сохранения сохраняет введённый текст и открытый диалог", async () => {
  vi.spyOn(api, "put").mockRejectedValue(new ApiError(422, { error: { code: "validation_error", message: "Сохраните переменную child_code", request_id: "test" } }));
  const { user } = renderWithProviders(<AgentPromptsPanel />);
  await user.click(await screen.findByRole("button", { name: /Запрос пересказа/ }));
  const editor = screen.getByRole("textbox", { name: "Текст сообщения" });
  await user.clear(editor);
  await user.paste("Текст без переменной");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Сохраните переменную child_code");
  expect(editor).toHaveValue("Текст без переменной");
  expect(screen.getByRole("dialog")).toBeInTheDocument();
});

test("поиск фильтрует фиксированный каталог", async () => {
  const { user } = renderWithProviders(<AgentPromptsPanel />);
  expect(await screen.findByRole("button", { name: /Запрос пересказа/ })).toBeInTheDocument();
  await user.type(screen.getByRole("textbox", { name: "Поиск инструкций" }), "нет совпадений");
  expect(screen.getByText("Инструкции не найдены")).toBeInTheDocument();
});
