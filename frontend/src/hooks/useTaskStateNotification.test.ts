import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { useTaskStateNotification } from "./useTaskStateNotification";
import { makeTask } from "@/test/factories";
import { TaskStatus } from "@/lib/types";

vi.mock("sonner", () => ({ toast: vi.fn() }));
afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); document.head.innerHTML = ""; document.title = ""; });

describe("task state notifications", () => {
  it.each([TaskStatus.PAUSED, TaskStatus.PLAN_REVIEW, TaskStatus.AWAITING_INPUT, TaskStatus.DONE, TaskStatus.FAILED])("отмечает %s, не дублирует и снимает отметку при возвращении", (status) => {
    document.title = "Tracker";
    document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender, unmount } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    expect(toast).not.toHaveBeenCalled();
    rerender({ value: { ...task, status } });
    expect(toast).toHaveBeenCalledTimes(1);
    expect(document.title).toContain(task.code);
    expect(document.title).not.toContain("🔴");
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.svg");
    rerender({ value: { ...task, status } });
    expect(toast).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue("visible");
    act(() => window.dispatchEvent(new Event("focus")));
    expect(document.title).toBe("Tracker");
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon.svg");
    unmount();
  });

  it("в активной карточке сохраняет точку до взаимодействия", () => {
    document.title = "Tracker";
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.DONE } });
    expect(toast).toHaveBeenCalledTimes(1);
    expect(document.title).toContain(task.code);
    expect(document.title).not.toContain("🔴");
    act(() => document.dispatchEvent(new Event("pointerdown")));
    expect(document.title).toBe("Tracker");
  });

  it("снимает индикатор при выходе из карточки", () => {
    document.title = "Tracker";
    document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender, unmount } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.PAUSED } });
    expect(document.title).toContain(task.code);
    expect(document.title).not.toContain("🔴");
    unmount();
    expect(document.title).toBe("Tracker");
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon.svg");
  });

  it("не уведомляет при открытии другой задачи и обычном запуске", () => {
    const task = makeTask({ status: TaskStatus.PAUSED });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.IN_PROGRESS } });
    rerender({ value: { ...task, id: "other", status: TaskStatus.FAILED } });
    expect(toast).not.toHaveBeenCalled();
  });
});
