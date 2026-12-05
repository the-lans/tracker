import { screen } from "@testing-library/react";
import { describe, expect } from "vitest";
import { FailureRecoveryButton } from "@/components/tasks/FailureRecoveryButton";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

describe("FailureRecoveryButton", () => {
  test("по умолчанию повторяет ноду", async ({ api }) => {
    const { user } = renderWithProviders(<FailureRecoveryButton taskId="t1" />);
    await user.click(screen.getByRole("button", { name: "Перезапустить с текущей ноды" }));
    expect(api.mutations()).toEqual([{ method: "POST", path: "/tasks/t1/restart", body: undefined }]);
  });
  test("пропуск ноды использует существующее действие", async ({ api }) => {
    const { user } = renderWithProviders(<FailureRecoveryButton taskId="t1" />);
    await user.click(screen.getByRole("button", { name: "Продолжить дальше" }));
    expect(api.mutations()).toEqual([{ method: "POST", path: "/tasks/t1/continue-after-failure", body: undefined }]);
  });
});
