import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { CompactDiagnostic } from "./CompactDiagnostic";


test("длинная ошибка изначально компактна, полный текст доступен в ограниченной области", async () => {
  const text = "Сбой исполнителя проверки\n" + "Traceback details\n".repeat(500) + "КОНЕЦ_ОШИБКИ";
  const { user } = renderWithProviders(<CompactDiagnostic text={text} role="alert" />);
  const details = screen.getByRole("alert");
  expect(details).not.toHaveAttribute("open");
  const summary = details.querySelector("summary")!;
  expect(summary.querySelector("span")!.textContent!.length).toBeLessThanOrEqual(321);
  expect(summary.querySelector("span")).toHaveClass("line-clamp-3");
  expect(screen.queryByText(/КОНЕЦ_ОШИБКИ/)).not.toBeInTheDocument();
  await user.click(summary);
  const full = await screen.findByText(/КОНЕЦ_ОШИБКИ/);
  expect(full.textContent).toBe(text);
  expect(full).toHaveClass("max-h-40", "overflow-auto");
  await user.click(summary);
  await waitFor(() => expect(screen.queryByText(/КОНЕЦ_ОШИБКИ/)).not.toBeInTheDocument());
});

test("короткая причина сохраняется, пустая диагностика не создаёт элемент", () => {
  const { rerender } = renderWithProviders(<CompactDiagnostic text="Нет доступа" role="status" />);
  expect(screen.getByText("Нет доступа")).toBeVisible();
  rerender(<CompactDiagnostic text={" \n "} role="status" />);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});
