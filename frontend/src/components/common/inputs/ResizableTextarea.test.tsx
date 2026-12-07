import { createRef } from "react";
import { fireEvent, screen } from "@testing-library/react";
import { expect, vi } from "vitest";
import { ResizableTextarea } from "@/components/common/inputs/ResizableTextarea";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

test("передаёт ref к полю и сохраняет обычный ввод", async () => {
  const ref = createRef<HTMLTextAreaElement>();
  const changed = vi.fn();
  renderWithProviders(<ResizableTextarea ref={ref} aria-label="Ответ" onChange={changed} />);
  expect(ref.current).toBe(screen.getByLabelText("Ответ"));
  fireEvent.change(ref.current!, { target: { value: "Текст ответа" } });
  expect(changed).toHaveBeenCalledOnce();
});

test("высота меняется стрелками и ограничена размером окна", async () => {
  vi.stubGlobal("innerHeight", 200);
  const { user } = renderWithProviders(<ResizableTextarea aria-label="Ответ" resizeLabel="Размер ответа" />);
  const field = screen.getByLabelText("Ответ");
  vi.spyOn(field, "getBoundingClientRect").mockImplementation(() => ({
    height: Number.parseFloat(field.style.height) || 64,
  }) as DOMRect);
  const handle = screen.getByRole("button", { name: "Размер ответа" });
  handle.focus();
  await user.keyboard("{ArrowUp}");
  expect(field).toHaveStyle({ height: "88px" });
  await user.keyboard("{ArrowUp}{ArrowUp}{ArrowUp}");
  expect(field).toHaveStyle({ height: "110px" });
  await user.keyboard("{ArrowDown}{ArrowDown}{ArrowDown}");
  expect(field).toHaveStyle({ height: "64px" });
});

test("заблокированное поле блокирует изменение высоты", () => {
  renderWithProviders(<ResizableTextarea aria-label="Ответ" disabled />);
  expect(screen.getByLabelText("Ответ")).toBeDisabled();
  expect(screen.getByRole("button", { name: "Изменить высоту поля ввода" })).toBeDisabled();
});

test("нижняя ручка увеличивает поле стрелкой вниз и уменьшает вверх", async () => {
  const { user } = renderWithProviders(<ResizableTextarea aria-label="Ответ" resizePosition="bottom" />);
  const field = screen.getByLabelText("Ответ");
  vi.spyOn(field, "getBoundingClientRect").mockImplementation(() => ({
    height: Number.parseFloat(field.style.height) || 64,
  }) as DOMRect);
  screen.getByRole("button", { name: "Изменить высоту поля ввода" }).focus();
  await user.keyboard("{ArrowDown}");
  expect(field).toHaveStyle({ height: "88px" });
  await user.keyboard("{ArrowUp}");
  expect(field).toHaveStyle({ height: "64px" });
});

test("слой текста повторяет стили поля и прокрутку без лишней строки", () => {
  const { container } = renderWithProviders(<ResizableTextarea aria-label="Ответ" textOverlay="Строка\n" className="p-3 text-base" />);
  const field = screen.getByLabelText("Ответ");
  const overlay = container.querySelector('[aria-hidden="true"]') as HTMLDivElement;
  expect(overlay).toHaveClass("p-3", "text-base");
  expect(overlay.style.scrollbarGutter).toBe("stable");
  expect(field.style.scrollbarGutter).toBe("stable");
  expect(overlay.querySelector("br")).toBeNull();
  fireEvent.scroll(field, { target: { scrollTop: 140, scrollLeft: 20 } });
  expect(overlay.scrollTop).toBe(140);
  expect(overlay.scrollLeft).toBe(20);
});

test("кнопка очистки заблокирована вместе с полем и для чтения", () => {
  const clear = vi.fn();
  const { rerender } = renderWithProviders(<ResizableTextarea value="Текст" onClear={clear} disabled />);
  expect(screen.getByRole("button", { name: "Очистить текст" })).toBeDisabled();
  rerender(<ResizableTextarea value="Текст" onClear={clear} readOnly />);
  expect(screen.getByRole("button", { name: "Очистить текст" })).toBeDisabled();
  expect(clear).not.toHaveBeenCalled();
});


test("очистка находится в одной колонке с ручкой внутри поля", () => {
  const clear = vi.fn();
  const { rerender } = renderWithProviders(<ResizableTextarea value="Текст" onClear={clear} />);
  expect(screen.getByRole("button", { name: "Очистить текст" })).toHaveClass("right-0", "top-8");
  rerender(<ResizableTextarea value="Текст" onClear={clear} resizePosition="bottom" />);
  expect(screen.getByRole("button", { name: "Очистить текст" })).toHaveClass("right-0", "bottom-8");
});
