import { screen, waitFor } from "@testing-library/react";
import { describe, expect } from "vitest";
import { CiAgentModelCard } from "@/components/profile/CiAgentModelCard";
import { makeUser } from "@/test/factories";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const options = [
  { id: "openai", label: "Codex (OpenAI)", models: ["gpt-6-luna"], efforts: ["low", "high"] },
  { id: "xai", label: "Grok (xAI)", models: ["grok-ci"], efforts: ["low", "high"] },
];

describe("CiAgentModelCard", () => {
  test("сохраняет провайдера, доступную модель и уровень рассуждений", async ({ api }) => {
    api.respond("GET /profile", makeUser());
    api.respond("GET /profile/ci-agent-options", options);
    api.respond("PUT /profile/ci-agent-model", makeUser({ ci_agent_provider: "xai", ci_agent_model: "grok-ci", ci_agent_effort: "high" }));
    const { user } = renderWithProviders(<CiAgentModelCard />);
    await waitFor(() => expect(screen.getByLabelText("Провайдер CI-агентов")).toHaveTextContent("Codex (OpenAI)"));
    expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();
    await user.click(screen.getByLabelText("Провайдер CI-агентов"));
    await user.click(await screen.findByRole("option", { name: "Grok (xAI)" }));
    expect(screen.getByLabelText("Модель для CI-агентов")).toHaveTextContent("grok-ci");
    await user.click(screen.getByLabelText("Уровень рассуждений CI-агентов"));
    await user.click(await screen.findByRole("option", { name: /^высокий$/ }));
    await user.click(screen.getByRole("button", { name: "Сохранить" }));
    await waitFor(() => expect(api.mutations()).toEqual([
      { method: "PUT", path: "/profile/ci-agent-model", body: { provider: "xai", model: "grok-ci", effort: "high" } },
    ]));
    await waitFor(() => expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled());
  });

  test("без подключённых аккаунтов запрещает сохранение", async ({ api }) => {
    api.respond("GET /profile", makeUser());
    api.respond("GET /profile/ci-agent-options", []);
    renderWithProviders(<CiAgentModelCard />);
    await screen.findByText("Подключите LLM-аккаунт, чтобы выбрать модель CI-агентов.");
    expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();
  });
  test("недоступная сохранённая модель видна и требует нового выбора", async ({ api }) => {
    api.respond("GET /profile", makeUser({ ci_agent_model: "removed-model" }));
    api.respond("GET /profile/ci-agent-options", options);
    renderWithProviders(<CiAgentModelCard />);
    await screen.findByRole("alert");
    expect(screen.getByLabelText("Модель для CI-агентов")).toHaveTextContent("removed-model");
    expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();
  });

});
