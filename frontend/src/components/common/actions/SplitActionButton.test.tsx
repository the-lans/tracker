import { useState } from "react";
import { screen } from "@testing-library/react";
import { RotateCcw, SkipForward } from "lucide-react";
import { describe, expect, vi } from "vitest";
import { SplitActionButton } from "@/components/common/actions/SplitActionButton";
import type { ButtonProps } from "@/components/ui/button";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

function Example({ onAction, disabled = false, variant = "secondary" }: {
  onAction: (value: string) => void;
  disabled?: boolean;
  variant?: ButtonProps["variant"];
}) {
  const [value, setValue] = useState("repeat");
  return <SplitActionButton value={value} onValueChange={setValue} onAction={onAction}
    label="Действие" disabled={disabled} variant={variant}
    actions={[
      { value: "repeat", label: "Повторить", icon: <RotateCcw /> },
      { value: "next", label: "Далее", icon: <SkipForward /> },
    ]} />;
}

describe("SplitActionButton", () => {
  test.for(["primary", "secondary", "danger", "outline"] as const)("одинаковая механика: %s", async (variant) => {
    const execute = vi.fn();
    const { user } = renderWithProviders(<Example onAction={execute} variant={variant} />);
    await user.click(screen.getByRole("combobox", { name: "Выбрать действие" }));
    await user.click(screen.getByRole("option", { name: "Далее" }));
    expect(execute).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Далее" }));
    expect(execute).toHaveBeenCalledExactlyOnceWith("next");
  });
  test("мышь не оставляет фокус на стрелке", async () => {
    const { user } = renderWithProviders(<Example onAction={vi.fn()} />);
    const trigger = screen.getByRole("combobox", { name: "Выбрать действие" });
    await user.click(trigger);
    await user.click(screen.getByRole("option", { name: "Далее" }));
    expect(trigger).not.toHaveFocus();
  });
  test("клавиатура возвращает фокус после закрытия меню", async () => {
    const { user } = renderWithProviders(<Example onAction={vi.fn()} />);
    const trigger = screen.getByRole("combobox", { name: "Выбрать действие" });
    trigger.focus();
    await user.keyboard("{ArrowDown}");
    await screen.findByRole("listbox");
    await user.keyboard("{Escape}");
    expect(trigger).toHaveFocus();
  });
  test("ожидание блокирует обе части", () => {
    renderWithProviders(<Example onAction={vi.fn()} disabled />);
    expect(screen.getByRole("button", { name: "Повторить" })).toBeDisabled();
    expect(screen.getByRole("combobox", { name: "Выбрать действие" })).toBeDisabled();
  });
});
