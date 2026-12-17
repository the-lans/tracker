import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { useTaskStateNotification } from "./useTaskStateNotification";
import { makeTask } from "@/test/factories";
import { TaskStatus } from "@/lib/types";

vi.mock("sonner", () => ({ toast: vi.fn() }));
afterEach(() => { vi.restoreAllMocks(); vi.clearAllMocks(); document.head.innerHTML = ""; document.title = ""; });

describe("task state notifications", () => {
  it.each([TaskStatus.PAUSED, TaskStatus.PLAN_REVIEW, TaskStatus.AWAITING_INPUT, TaskStatus.REBASE_CONFLICT])("отмечает %s, не дублирует и снимает отметку при возвращении", (status) => {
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
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.png");
    rerender({ value: { ...task, status } });
    expect(toast).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue("visible");
    act(() => window.dispatchEvent(new Event("focus")));
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.png");
    act(() => document.dispatchEvent(new Event("pointerdown")));
    expect(document.title).toBe("Tracker");
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon.svg");
    unmount();
  });

  it("создаёт favicon при его отсутствии и удаляет при выходе", () => {
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender, unmount } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.PAUSED } });
    const icon = document.querySelector('link[rel="icon"]');
    expect(icon?.getAttribute("href")).toBe("/favicon-unread.png");
    expect(icon?.getAttribute("type")).toBe("image/png");
    unmount();
    expect(document.querySelector('link[rel="icon"]')).toBeNull();
  });

  it("в активной карточке сохраняет точку до взаимодействия", () => {
    document.title = "Tracker";
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    vi.spyOn(document, "hasFocus").mockReturnValue(true);
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.PLAN_REVIEW } });
    expect(toast).toHaveBeenCalledTimes(1);
    expect(document.title).toContain(task.code);
    expect(document.title).not.toContain("🔴");
    act(() => document.dispatchEvent(new Event("pointerdown")));
    expect(document.title).toBe("Tracker");
  });

  it.each(["pointerdown", "keydown"])("снимает точку по %s до обновления фокуса в WebKit", (event) => {
    document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
    vi.spyOn(document, "hasFocus").mockReturnValue(false);
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.PAUSED } });
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.png");
    act(() => document.dispatchEvent(new Event(event)));
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon.svg");
  });

  it.each(["pointerdown", "keydown"])("не снимает точку по %s в скрытой вкладке", (event) => {
    document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.PAUSED } });
    act(() => document.dispatchEvent(new Event(event)));
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.png");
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

  it("уведомляет при запуске, но не при открытии другой задачи", () => {
    const task = makeTask({ status: TaskStatus.PAUSED });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.IN_PROGRESS } });
    rerender({ value: { ...task, id: "other", status: TaskStatus.FAILED } });
    expect(toast).toHaveBeenCalledTimes(1);
  });

  it.each([TaskStatus.IN_PROGRESS, TaskStatus.QUEUED, TaskStatus.AWAITING_LIMIT, TaskStatus.DONE, TaskStatus.FAILED])("не отмечает %s и снимает прежнюю точку", (status) => {
    document.title = "Tracker";
    document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
    const task = makeTask({ status: TaskStatus.IN_PROGRESS });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.PAUSED } });
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.png");
    rerender({ value: { ...task, status } });
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon.svg");
    expect(document.title).toBe("Tracker");
  });

  it("при запуске из очереди уведомляет без красной точки", () => {
    document.head.insertAdjacentHTML("beforeend", '<link rel="icon" href="/favicon.svg">');
    const task = makeTask({ status: TaskStatus.QUEUED });
    const { rerender } = renderHook(({ value }) => useTaskStateNotification(value), { initialProps: { value: task } });
    rerender({ value: { ...task, status: TaskStatus.IN_PROGRESS } });
    expect(toast).toHaveBeenCalledTimes(1);
    expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon.svg");
  });

});
