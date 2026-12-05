import { screen } from "@testing-library/react";
import { describe, expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { DockerImagePolicy } from "@/components/admin/DockerImagePolicy";
import { PeriodicScheduleType, type PeriodicTask } from "@/lib/types";

const task: PeriodicTask = {
  id: "cleanup", name: "purge_unused_docker_images", display_name: "Очистка", description: "",
  task_path: "tasks.periodic.purge_unused_docker_images", schedule_type: PeriodicScheduleType.INTERVAL,
  interval_seconds: 86400, crontab_expression: null, is_enabled: true,
  last_run_at: null, last_run_status: null, next_run_at: null,
  image_retention_days: 7, last_result: "Удалено образов: 2. Освобождено: 120 байт.",
};

describe("DockerImagePolicy", () => {
  test("сохраняет срок и показывает последний результат", async ({ api }) => {
    api.respond("PATCH /periodic-tasks/cleanup", { ...task, image_retention_days: 14 });
    const { user } = renderWithProviders(<DockerImagePolicy task={task} />);
    const field = screen.getByRole("spinbutton", { name: "Дней без использования" });
    await user.clear(field);
    await user.type(field, "14");
    await user.click(screen.getByRole("button", { name: "Сохранить срок хранения образов" }));
    expect(api.mutations()[0].body).toEqual({ image_retention_days: 14 });
    await user.click(screen.getByText("Результат очистки"));
    expect(screen.getByText(task.last_result!)).toBeVisible();
  });

  test("не сохраняет недопустимый срок", async () => {
    const { user } = renderWithProviders(<DockerImagePolicy task={task} />);
    const field = screen.getByRole("spinbutton");
    await user.clear(field);
    await user.type(field, "0");
    expect(screen.getByRole("button", { name: "Сохранить срок хранения образов" })).toBeDisabled();
  });
});
