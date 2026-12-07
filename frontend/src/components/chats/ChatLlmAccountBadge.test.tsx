import { act, screen } from "@testing-library/react";
import { expect } from "vitest";
import { ChatLlmAccountBadge } from "./ChatLlmAccountBadge";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { makeLlmAccount } from "@/test/factories";
import type { LlmAccount } from "@/lib/types";

const account = makeLlmAccount({ id: "a1", provider: "openai", label: "Codex - smartinfotrader@gmail.com", default_model: "gpt-6.1-sol", reports_usage: true, usage_5h_pct: "26", usage_week_pct: "64" });

test("показывает стартовый аккаунт и лимиты до выбора чата и первой генерации", async ({ api }) => {
  api.respond("GET /profile", { chat_start_llm_account_id: "a1" });
  api.respond("GET /llm-accounts", [account]);
  api.respond("GET /llm-accounts/providers", [{ id: "openai", label: "Codex (OpenAI)" }]);
  renderWithProviders(<ChatLlmAccountBadge />);
  const badge = await screen.findByLabelText("Стартовый LLM-аккаунт");
  expect(badge).toHaveTextContent("smartinfotrader@gmail.com · Codex (OpenAI) · gpt-6.1-sol");
  expect(badge).toHaveTextContent("5 ч 26% · нед. 64%");
});

test("фактический маршрут имеет приоритет над настройкой старта", async ({ api }) => {
  api.respond("GET /profile", { chat_start_llm_account_id: "other" });
  api.respond("GET /llm-accounts", [account]);
  renderWithProviders(<ChatLlmAccountBadge accountId="a1" />);
  expect(await screen.findByLabelText("Текущий LLM-аккаунт")).toHaveTextContent(account.label);
  expect(screen.queryByText("Стартовый аккаунт")).toBeNull();
});

test("автоматический выбор отображается явно, без выдуманного аккаунта", async ({ api }) => {
  api.respond("GET /profile", { chat_start_llm_account_id: null });
  renderWithProviders(<ChatLlmAccountBadge />);
  expect(await screen.findByText("Автоматический выбор LLM-аккаунта")).toBeVisible();
});

test("медленная загрузка аккаунтов не оставляет пустую плашку", async ({ api }) => {
  let complete!: (accounts: LlmAccount[]) => void;
  const pending = new Promise<LlmAccount[]>(resolve => { complete = resolve; });
  api.respond("GET /llm-accounts", () => pending);
  renderWithProviders(<ChatLlmAccountBadge accountId="a1" />);
  expect(await screen.findByText("Загрузка LLM-аккаунта…")).toBeVisible();
  await act(async () => { complete([account]); });
  expect(await screen.findByLabelText("Текущий LLM-аккаунт")).toHaveTextContent(account.label);
});

test("ошибка загрузки аккаунтов видна пользователю", async ({ api }) => {
  api.respond("GET /llm-accounts", { error: { status: 503, message: "Недоступно" } });
  renderWithProviders(<ChatLlmAccountBadge accountId="a1" />);
  expect(await screen.findByText("Не удалось загрузить LLM-аккаунт")).toBeVisible();
});
