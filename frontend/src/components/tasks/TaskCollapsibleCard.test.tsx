import { screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, vi } from "vitest";
import { test } from "@/test/fixtures";
import { makeCurrentUser, makeTask } from "@/test/factories";
import { renderWithProviders } from "@/test/renderWithProviders";
import { TaskCollapsibleCard } from "./TaskCollapsibleCard";
import { TaskOverviewPanel } from "./TaskOverviewPanel";

function clearPreferences() {
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith("tracker.task-card:")) localStorage.removeItem(key);
  }
}
beforeEach(clearPreferences);
afterEach(() => { vi.restoreAllMocks(); clearPreferences(); });

const titles = ["Ноды пайплайна", "Системные промты задачи", "Репозитории", "Переменные задачи", "Артефакты", "Стартовый LLM-аккаунт", "Очередь"];

test.for(["p1", null])("все семь блоков обзора сворачиваются независимо, пайплайн: %s", async (pipelineId) => {
  const { user } = renderWithProviders(<TaskOverviewPanel task={makeTask({ pipeline_id: pipelineId })} nodeLogs={[]} />);
  for (const title of titles) {
    const toggle = await screen.findByRole("button", { name: `Свернуть блок «${title}»` });
    const panel = document.getElementById(toggle.getAttribute("aria-controls")!)!;
    expect(panel).toBeVisible();
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(panel).not.toBeVisible();
    expect(screen.getAllByRole("button", { name: /^Развернуть блок/ })).toHaveLength(titles.indexOf(title) + 1);
  }
  for (const title of titles) {
    await user.click(screen.getByRole("button", { name: `Развернуть блок «${title}»` }));
    expect(screen.getByRole("button", { name: `Свернуть блок «${title}»` })).toHaveAttribute("aria-expanded", "true");
  }
});

test("сворачивание не теряет введённую переменную", async () => {
  const { user } = renderWithProviders(<TaskOverviewPanel task={makeTask()} nodeLogs={[]} />);
  const key = await screen.findByRole("textbox", { name: "Ключ переменной" });
  const value = screen.getByRole("textbox", { name: "Значение переменной" });
  await user.type(key, "API_URL"); await user.type(value, "https://example.test");
  await user.click(screen.getByRole("button", { name: "Свернуть блок «Переменные задачи»" }));
  expect(key).not.toBeVisible();
  await user.click(screen.getByRole("button", { name: "Развернуть блок «Переменные задачи»" }));
  expect(key).toHaveValue("API_URL"); expect(value).toHaveValue("https://example.test");
});

test("состояние сохраняется при повторном открытии и изолировано по задаче и пользователю", async () => {
  const card = (taskId: string) => <TaskCollapsibleCard taskId={taskId} section="nodes" title="Ноды пайплайна">Содержимое</TaskCollapsibleCard>;
  const owner = makeCurrentUser({ id: "owner" });
  const first = renderWithProviders(card("t1"), { currentUser: owner });
  await first.user.click(screen.getByRole("button")); first.unmount();
  const second = renderWithProviders(card("t1"), { currentUser: owner });
  expect(screen.getByRole("button")).toHaveAttribute("aria-expanded", "false");
  second.rerender(card("t2"));
  expect(screen.getByRole("button")).toHaveAttribute("aria-expanded", "true");
  second.rerender(card("t1"));
  expect(screen.getByRole("button")).toHaveAttribute("aria-expanded", "false");
  second.unmount();
  renderWithProviders(card("t1"), { currentUser: makeCurrentUser({ id: "another" }) });
  expect(screen.getByRole("button")).toHaveAttribute("aria-expanded", "true");
});

test("кнопки заголовка работают в свёрнутом блоке и не переключают его", async () => {
  const { user } = renderWithProviders(<TaskOverviewPanel task={makeTask()} nodeLogs={[]} />);
  await user.click(await screen.findByRole("button", { name: "Свернуть блок «Репозитории»" }));
  const region = screen.getByRole("region", { name: "Репозитории" });
  const toggle = within(region).getByRole("button", { name: "Развернуть блок «Репозитории»" });
  await user.click(within(region).getByRole("button", { name: "Добавить" }));
  expect(await screen.findByRole("dialog")).toBeVisible();
  expect(toggle).toHaveAttribute("aria-expanded", "false");
});

test("сворачивание доступно без localStorage и с клавиатуры", async () => {
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("unavailable"); });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("unavailable"); });
  const { user } = renderWithProviders(<TaskCollapsibleCard taskId="t1" section="files" title="Артефакты">Файлы</TaskCollapsibleCard>);
  const toggle = screen.getByRole("button");
  toggle.focus(); await user.keyboard("{Enter}");
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  await user.keyboard(" ");
  expect(toggle).toHaveAttribute("aria-expanded", "true");
});
