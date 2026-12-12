import { act, screen, within } from "@testing-library/react";
import { describe, expect } from "vitest";
import { TaskStopButton } from "./TaskStopButton";
import { ManualRequestStatus } from "@/lib/types";
import { makeManualRequest } from "@/test/factories";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

describe("TaskStopButton", () => {
  test.for([false, true])("%s: сначала остановка, затем отдельное завершение", async (manual, { api }) => {
    if (manual) api.respond("GET /tasks/t1/manual-queue", [makeManualRequest({ status: ManualRequestStatus.PROCESSING })]);
    const { user, rerender } = renderWithProviders(<TaskStopButton taskId="t1" canStopTask />);
    const stop = await screen.findByRole("button", { name: "Остановить" });
    expect(stop.className).toContain("bg-danger-tint");
    api.respond("GET /tasks/t1/manual-queue", []);
    await user.click(stop);
    expect(api.mutations()).toEqual([]);
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Остановить" }));
    expect(api.mutations().map(r => r.path)).toEqual(["/tasks/t1/stop"]);
    expect(screen.queryByRole("button", { name: "Готово" })).not.toBeInTheDocument();
    api.respond("GET /tasks/t1/manual-queue", []);
    rerender(<TaskStopButton taskId="t1" canStopTask paused />);
    // Без активного запроса на паузе завершение требует отдельного подтверждения.
    const done = await screen.findByRole("button", { name: "Готово" });
    expect(done.className).toContain("bg-success-tint");
    await user.click(done);
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Готово" }));
    expect(api.mutations().map(r => r.path)).toEqual(["/tasks/t1/stop", "/tasks/t1/complete"]);
  });

  test("свободный промпт до пайплайна: после остановки появляется отдельное завершение", async ({ api }) => {
    api.respond("GET /tasks/t1/manual-queue", [makeManualRequest({ status: ManualRequestStatus.PROCESSING })]);
    const { user } = renderWithProviders(<TaskStopButton taskId="t1" canStopTask={false} canCompleteTask />);
    const stop = await screen.findByRole("button", { name: "Остановить промт" });
    api.respond("GET /tasks/t1/manual-queue", []);
    await user.click(stop);
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Остановить" }));
    expect(api.mutations().map(r => r.path)).toEqual(["/tasks/t1/manual-queue/mq1/stop"]);
    await user.click(await screen.findByRole("button", { name: "Готово" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Готово" }));
    expect(api.mutations().map(r => r.path)).toEqual(["/tasks/t1/manual-queue/mq1/stop", "/tasks/t1/complete"]);
  });

  test("на паузе свободный промт останавливается без завершения задачи", async ({ api }) => {
    api.respond("GET /tasks/t1/manual-queue", [makeManualRequest({ status: ManualRequestStatus.PROCESSING })]);
    const { user } = renderWithProviders(<TaskStopButton taskId="t1" canStopTask paused />);
    await user.click(await screen.findByRole("button", { name: "Остановить" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Остановить" }));
    expect(api.mutations().map(r => r.path)).toEqual(["/tasks/t1/manual-queue/mq1/stop"]);
  });

  test("не показывает завершение до загрузки очереди", async ({ api }) => {
    let resolveQueue: (value: ReturnType<typeof makeManualRequest>[]) => void = () => {};
    api.respond("GET /tasks/t1/manual-queue", () => new Promise<ReturnType<typeof makeManualRequest>[]>(resolve => { resolveQueue = resolve; }));
    renderWithProviders(<TaskStopButton taskId="t1" canStopTask paused />);
    await expect.poll(() => api.requests.length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: "Готово" })).not.toBeInTheDocument();
    await act(async () => resolveQueue([makeManualRequest({ status: ManualRequestStatus.PROCESSING })]));
    expect(await screen.findByRole("button", { name: "Остановить" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Готово" })).not.toBeInTheDocument();
  });

  test("открытое подтверждение остановки не меняется на завершение", async ({ api }) => {
    const { user, rerender } = renderWithProviders(<TaskStopButton taskId="t1" canStopTask />);
    await user.click(await screen.findByRole("button", { name: "Остановить" }));
    rerender(<TaskStopButton taskId="t1" canStopTask paused />);
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByRole("button", { name: "Готово" })).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("button", { name: "Остановить" }));
    expect(api.mutations()).toEqual([]);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Готово" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Готово" }));
    expect(api.mutations().map(r => r.path)).toEqual(["/tasks/t1/complete"]);
  });

  test("завершение свободного чата доступно и после повторного открытия", async () => {
    const view = renderWithProviders(<TaskStopButton taskId="t1" canStopTask={false} canCompleteTask />);
    expect(await screen.findByRole("button", { name: "Готово" })).toBeInTheDocument();
    view.unmount();
    renderWithProviders(<TaskStopButton taskId="t1" canStopTask={false} canCompleteTask />);
    expect(await screen.findByRole("button", { name: "Готово" })).toBeInTheDocument();
  });

  test("ошибка остановки не превращает кнопку в завершение", async ({ api, toasts }) => {
    api.respond("POST /tasks/t1/stop", { error: { status: 409, message: "Задача уже завершает выполнение" } });
    const { user } = renderWithProviders(<TaskStopButton taskId="t1" canStopTask />);
    await user.click(await screen.findByRole("button", { name: "Остановить" }));
    await user.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Остановить" }));
    await expect.poll(() => toasts.error).toHaveBeenCalledWith("Задача уже завершает выполнение");
    expect(screen.queryByRole("button", { name: "Готово" })).not.toBeInTheDocument();
  });
});
