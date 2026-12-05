import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { useClock } from "./useClock";

afterEach(() => vi.useRealTimers());

test("обновляет время и освобождает таймер", () => {
  vi.useFakeTimers();
  vi.setSystemTime(0);
  const { result, unmount } = renderHook(() => useClock(1000));
  expect(result.current).toBe(0);
  act(() => vi.advanceTimersByTime(1000));
  expect(result.current).toBe(1000);
  unmount();
  expect(vi.getTimerCount()).toBe(0);
});

test("не создаёт таймер, пока часы отключены", () => {
  vi.useFakeTimers();
  const { rerender, unmount } = renderHook(({ enabled }) => useClock(1000, enabled), {
    initialProps: { enabled: false },
  });
  expect(vi.getTimerCount()).toBe(0);
  rerender({ enabled: true });
  expect(vi.getTimerCount()).toBe(1);
  rerender({ enabled: false });
  expect(vi.getTimerCount()).toBe(0);
  unmount();
});
