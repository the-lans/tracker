import { screen, within } from "@testing-library/react";
import { describe, expect, vi } from "vitest";
import { DailyPlansTab } from "@/components/daily/DailyPlansTab";
import type { MockedApi } from "@/test/apiMock";
import { makeDailyCalendar, makeDailyPlan } from "@/test/factories";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

function renderPlans(api: MockedApi, plans = [makeDailyPlan({ id: "p1", day: "2026-11-16", content: "План" })]) {
  api.respond("GET /daily/plans", plans);
  return renderWithProviders(<DailyPlansTab calendar={makeDailyCalendar()} />);
}

describe("DailyPlansTab", () => {
  test.for([
    { mobile: true, pageSize: 14 },
    { mobile: false, pageSize: 21 },
  ])("даты загружаются порциями по $pageSize", async ({ mobile, pageSize }, { api }) => {
    vi.stubGlobal("matchMedia", () => ({
      matches: mobile,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    const plans = Array.from({ length: pageSize * 2 + 3 }, (_, index) => {
      const date = new Date(Date.UTC(2026, 10, 16 - index));
      return makeDailyPlan({ id: `p${index}`, day: date.toISOString().slice(0, 10), content: `План ${index}` });
    });
    const { user } = renderPlans(api, plans.slice(0, pageSize + 1));
    const list = await screen.findByRole("list", { name: "Планы" });
    expect(within(list).getAllByRole("button")).toHaveLength(pageSize);
    expect(api.queriesOf("GET /daily/plans")).toEqual([{ limit: String(pageSize + 1) }]);

    api.respond("GET /daily/plans", plans.slice(pageSize, pageSize * 2 + 1));
    await user.click(screen.getByRole("button", { name: "Вывести ещё…" }));
    expect(within(list).getAllByRole("button")).toHaveLength(pageSize * 2);
    expect(api.queriesOf("GET /daily/plans").at(-1)).toEqual({
      limit: String(pageSize + 1), before: plans[pageSize - 1].day,
    });

    api.respond("GET /daily/plans", plans.slice(pageSize * 2));
    await user.click(screen.getByRole("button", { name: "Вывести ещё…" }));
    expect(within(list).getAllByRole("button")).toHaveLength(plans.length);
    expect(screen.queryByRole("button", { name: "Вывести ещё…" })).not.toBeInTheDocument();
    await user.click(within(list).getAllByRole("button").at(-1)!);
    expect(screen.getByLabelText("Текст плана")).toHaveValue(plans.at(-1)!.content);
  });

  test("последняя полная порция не предлагает загрузку", async ({ api }) => {
    renderPlans(api, Array.from({ length: 21 }, (_, index) => makeDailyPlan({ id: `p${index}` })));
    expect(await screen.findByRole("list", { name: "Планы" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Вывести ещё…" })).not.toBeInTheDocument();
  });

  test("ошибка подгрузки сохраняет список и позволяет повторить", async ({ api }) => {
    const plans = Array.from({ length: 22 }, (_, index) => makeDailyPlan({ id: `p${index}` }));
    const { user } = renderPlans(api, plans);
    const list = await screen.findByRole("list", { name: "Планы" });
    api.respond("GET /daily/plans", { error: { status: 503, message: "Недоступно" } });
    await user.click(screen.getByRole("button", { name: "Вывести ещё…" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Не удалось загрузить даты");
    expect(within(list).getAllByRole("button")).toHaveLength(21);
    api.respond("GET /daily/plans", plans.slice(21));
    await user.click(screen.getByRole("button", { name: "Вывести ещё…" }));
    expect(within(list).getAllByRole("button")).toHaveLength(22);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  test("без планов — подсказка, новый план — на сегодня", async ({ api }) => {
    api.respond("POST /daily/plans", makeDailyPlan());
    const { user } = renderPlans(api, []);

    expect(await screen.findByText("Планов пока нет")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Новый план" }));

    expect(api.mutations()).toEqual([{ method: "POST", path: "/daily/plans", body: { day: "2026-11-16" } }]);
  });

  test("день с планом не предлагается — по умолчанию следующий свободный", async ({ api }) => {
    api.respond("POST /daily/plans", makeDailyPlan({ id: "p2", day: "2026-11-17" }));
    const { user } = renderPlans(api);
    await screen.findByLabelText("Текст плана");

    await user.click(screen.getByRole("button", { name: "Новый план" }));

    expect(api.mutations()).toEqual([{ method: "POST", path: "/daily/plans", body: { day: "2026-11-17" } }]);
  });

  test("правка сохраняется только после изменения", async ({ api }) => {
    const { user } = renderPlans(api);
    const text = await screen.findByLabelText("Текст плана");
    expect(screen.getByRole("button", { name: "Сохранить" })).toBeDisabled();

    await user.type(text, " дополнен");
    await user.click(screen.getByRole("button", { name: "Сохранить" }));

    expect(api.mutations()).toEqual([
      { method: "PUT", path: "/daily/plans/p1", body: { content: "План дополнен" } },
    ]);
  });

  test("пересборка — только после подтверждения", async ({ api }) => {
    api.respond("POST /daily/plans/p1/regenerate", makeDailyPlan({ content: "Заново" }));
    const { user } = renderPlans(api);

    await user.click(await screen.findByRole("button", { name: "Пересобрать по шаблону" }));
    expect(api.mutations()).toEqual([]);
    await user.click(screen.getByRole("button", { name: "Пересобрать" }));

    expect(api.mutations()).toEqual([{ method: "POST", path: "/daily/plans/p1/regenerate", body: undefined }]);
  });
});
