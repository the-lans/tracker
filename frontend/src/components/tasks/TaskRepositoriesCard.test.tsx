import { screen, within } from "@testing-library/react";
import { describe, expect } from "vitest";
import { TaskRepositoriesCard } from "@/components/tasks/TaskRepositoriesCard";
import { test } from "@/test/fixtures";
import { makeRepository, makeTask, makeTaskRepository } from "@/test/factories";
import { renderWithProviders } from "@/test/renderWithProviders";
import { TaskStatus, type Task } from "@/lib/types";

const EMPTY_TITLE = "Репозитории не привязаны";
const NOT_CLONED = "ещё не склонирован";

function renderCard(task: Partial<Task> = {}) {
  return renderWithProviders(<TaskRepositoriesCard task={makeTask({ id: "t1", ...task })} />);
}

describe("TaskRepositoriesCard", () => {
  test.for([
    { state: "загрузка", response: () => new Promise(() => {}), loading: true },
    { state: "пустой список", response: [], loading: false },
  ])("$state", async ({ response, loading }, { api }) => {
    api.respond("GET /tasks/t1/repositories", response);
    renderCard();

    if (loading) {
      expect(await screen.findByRole("status")).toHaveTextContent("Загрузка…");
      expect(screen.queryByText(EMPTY_TITLE)).not.toBeInTheDocument();
    } else {
      expect(await screen.findByText(EMPTY_TITLE)).toBeInTheDocument();
      expect(screen.queryByRole("status")).not.toBeInTheDocument();
    }
  });

  test.for([
    { status: TaskStatus.NEW, canAdd: true },
    { status: TaskStatus.IN_PROGRESS, canAdd: true },
    { status: TaskStatus.FAILED, canAdd: true },
    { status: TaskStatus.DONE, canAdd: false },
    { status: TaskStatus.ARCHIVED, canAdd: false },
  ])("$status: добавить — $canAdd", async ({ status, canAdd }, { api }) => {
    api.respond("GET /tasks/t1/repositories", []);
    renderCard({ status });

    await screen.findByText(EMPTY_TITLE);
    expect(Boolean(screen.queryByRole("button", { name: "Добавить" }))).toBe(canAdd);
  });

  test("диалог предлагает только не привязанные, роль по умолчанию — чтение", async ({ api }) => {
    api.respond("GET /tasks/t1/repositories", [makeTaskRepository({ repository_id: "r1" })]);
    api.respond("GET /repositories", [
      makeRepository({ id: "r1", name: "backend" }),
      makeRepository({ id: "r2", name: "frontend", default_branch: "develop" }),
    ]);
    api.respond("POST /tasks/t1/repositories", []);
    const { user } = renderCard({ status: TaskStatus.PAUSED });

    await user.click(await screen.findByRole("button", { name: "Добавить" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByText("backend")).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole("checkbox"));
    await user.click(within(dialog).getByRole("button", { name: "Добавить" }));

    expect(api.mutations()).toEqual([
      {
        method: "POST",
        path: "/tasks/t1/repositories",
        body: {
          repositories: [{ repository_id: "r2", role: "read_only", base_branch: "develop" }],
        },
      },
    ]);
  });

  test.for([
    { case: "до запуска, не склонирован", status: TaskStatus.NEW, cloned: false, chat: false, removable: true },
    { case: "в «Ошибке», не склонирован", status: TaskStatus.FAILED, cloned: false, chat: false, removable: true },
    { case: "уже склонирован", status: TaskStatus.NEW, cloned: true, chat: false, removable: true },
    { case: "идёт прогон", status: TaskStatus.PAUSED, cloned: false, chat: false, removable: false },
    { case: "идёт чат", status: TaskStatus.REFINING, cloned: false, chat: true, removable: false },
  ])("$case: убрать — $removable", async ({ status, cloned, chat, removable }, { api }) => {
    api.respond("GET /tasks/t1/repositories", [
      makeTaskRepository({ id: "tr1", repository_id: "r1", cloned_at: cloned ? "2026-11-14T10:00:00Z" : null }),
    ]);
    api.respond("GET /repositories", [makeRepository({ id: "r1", name: "backend" })]);
    renderCard({ status, chat_active: chat });

    await screen.findByText("backend");
    expect(Boolean(screen.queryByText(NOT_CLONED))).toBe(!cloned);
    expect(Boolean(screen.queryByRole("button", { name: "Удалить backend" }))).toBe(removable);
  });

  test.for([null, "2026-12-17T00:00:00Z"])("убрать привязку с cloned_at=%s — после подтверждения", async (cloned_at, { api }) => {
    api.respond("GET /tasks/t1/repositories", [
      makeTaskRepository({ id: "tr1", repository_id: "r1", cloned_at }),
    ]);
    api.respond("GET /repositories", [makeRepository({ id: "r1", name: "backend" })]);
    api.respond("DELETE /tasks/t1/repositories/tr1", null);
    const { user } = renderCard({ status: TaskStatus.NEW });

    await user.click(await screen.findByRole("button", { name: "Удалить backend" }));
    expect(await screen.findByText(/Его файлы на диске сохранятся/)).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Удалить" }));

    expect(api.mutations()).toEqual([
      { method: "DELETE", path: "/tasks/t1/repositories/tr1", body: undefined },
    ]);
  });

  test.for([TaskStatus.NEW, TaskStatus.IN_PROGRESS, TaskStatus.PAUSED, TaskStatus.REFINING])("сохраняет базовую ветку: %s", async (status, { api }) => {
    let attached = makeTaskRepository({ id: "tr1", repository_id: "r1", base_branch: "master", cloned_at: null });
    api.respond("GET /tasks/t1/repositories", () => [attached]);
    api.respond("GET /repositories", [makeRepository({ id: "r1", name: "backend" })]);
    api.respond("PATCH /tasks/t1/repositories/tr1", () => {
      attached = { ...attached, base_branch: "dev" };
      return attached;
    });
    const { user } = renderCard({ status });
    const field = await screen.findByRole("textbox", { name: "Базовая ветка backend" });
    await user.clear(field);
    await user.type(field, "dev");
    await user.click(screen.getByRole("button", { name: "Сохранить базовую ветку backend" }));
    expect(api.mutations()).toEqual([{ method: "PATCH", path: "/tasks/t1/repositories/tr1", body: { base_branch: "dev" } }]);
    expect(await screen.findByDisplayValue("dev")).toBeEnabled();
  });

  test("показывает запрос ребейза у склонированного репозитория во время выполнения", async ({ api }) => {
    api.respond("GET /tasks/t1/repositories", [makeTaskRepository({ repository_id: "r1", rebase_requested_at: "2026-12-30T00:00:00Z" })]);
    api.respond("GET /repositories", [makeRepository({ id: "r1", name: "backend" })]);
    renderCard({ status: TaskStatus.IN_PROGRESS });
    expect(await screen.findByText("ребейз запрошен")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Базовая ветка backend" })).toBeEnabled();
  });

  test.for([
    { status: TaskStatus.DONE, cloned: true, chat: false },
    { status: TaskStatus.ARCHIVED, cloned: false, chat: false },
  ])("блокирует базовую ветку: $status / cloned=$cloned / chat=$chat", async ({ status, cloned, chat }, { api }) => {
    api.respond("GET /tasks/t1/repositories", [makeTaskRepository({ id: "tr1", repository_id: "r1", cloned_at: cloned ? "2026-12-17T00:00:00Z" : null })]);
    api.respond("GET /repositories", [makeRepository({ id: "r1", name: "backend" })]);
    renderCard({ status, chat_active: chat });
    expect(await screen.findByRole("textbox", { name: "Базовая ветка backend" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Сохранить базовую ветку backend" })).not.toBeInTheDocument();
  });


  test("блокирует поле при завершении и показывает сохранённую ветку вместо черновика", async ({ api }) => {
    const task = makeTask({ id: "t1", status: TaskStatus.NEW });
    api.respond("GET /tasks/t1/repositories", [makeTaskRepository({ id: "tr1", repository_id: "r1", base_branch: "master", cloned_at: null })]);
    api.respond("GET /repositories", [makeRepository({ id: "r1", name: "backend" })]);
    const { user, rerender } = renderWithProviders(<TaskRepositoriesCard task={task} />);
    const field = await screen.findByRole("textbox", { name: "Базовая ветка backend" });
    await user.clear(field);
    await user.type(field, "unsaved");
    rerender(<TaskRepositoriesCard task={{ ...task, status: TaskStatus.DONE }} />);
    expect(field).toBeDisabled();
    expect(field).toHaveValue("master");
    expect(api.mutations()).toEqual([]);
  });

});
