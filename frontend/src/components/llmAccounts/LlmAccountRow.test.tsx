import { screen } from "@testing-library/react";
import { expect, vi } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { makeLlmAccount } from "@/test/factories";
import { LlmAccountStatus } from "@/lib/types";
import { LlmAccountRow } from "./LlmAccountRow";

test("показывает причину автоматического отключения", () => {
  const reason = "Модель gpt-6.1-sol недоступна для этой учётной записи";
  renderWithProviders(<LlmAccountRow account={makeLlmAccount({status: LlmAccountStatus.DISABLED, disabled_reason: reason})}
    onEdit={vi.fn()} onLogin={vi.fn()} />);
  expect(screen.getByText(reason)).toBeVisible();
  expect(screen.getByRole("button", {name: "Включить"})).toBeEnabled();
});
