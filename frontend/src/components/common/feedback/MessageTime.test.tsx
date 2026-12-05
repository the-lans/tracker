import { act, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { MessageTime } from "./MessageTime";

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

test("в списке сегодня показывает время, за прошлый день — дату и время", () => {
  vi.spyOn(Date, "now").mockReturnValue(new Date(2026, 11, 6, 15).getTime());
  const today = new Date(2026, 11, 6, 13, 15).toISOString();
  const yesterday = new Date(2026, 11, 5, 9, 30).toISOString();
  const { rerender } = render(<MessageTime value={today} withDate />);
  expect(screen.getByText("13:15")).toHaveAttribute("datetime", today);
  rerender(<MessageTime value={yesterday} withDate />);
  expect(screen.getByText("05.12.2026 09:30")).toHaveAttribute("datetime", yesterday);
  rerender(<MessageTime value={yesterday} />);
  expect(screen.getByText("09:30")).toBeVisible();
  rerender(<MessageTime value={null} withDate />);
  expect(document.querySelector("time")).toBeNull();
});


test("после полуночи добавляет дату без нового сообщения", () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date(2026, 11, 6, 23, 59));
  const value = new Date(2026, 11, 6, 23, 55).toISOString();
  const { unmount } = render(<MessageTime value={value} withDate />);
  expect(screen.getByText("23:55")).toBeVisible();
  act(() => vi.advanceTimersByTime(60_000));
  expect(screen.getByText("06.12.2026 23:55")).toBeVisible();
  unmount();
});
