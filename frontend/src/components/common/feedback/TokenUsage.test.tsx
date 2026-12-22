import { screen, within } from "@testing-library/react";
import { describe, expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { MessageBubble } from "./MessageBubble";
import { TokenUsageDetails } from "./TokenUsage";
import { tokenCost, type TokenUsageSummary } from "@/lib/tokenUsage";
import { NodeUsagePanel } from "@/components/tasks/NodeUsagePanel";

export const usage: TokenUsageSummary = {
  input_tokens: 12000, output_tokens: 1500, cache_read_tokens: 8000,
  cache_write_tokens: 1000, reasoning_tokens: 400,
  cost_usd: "0.0345", turns: 2, measured_turns: 2, priced_turns: 2,
  models: ["claude-sonnet-5-5"], pricing_versions: ["2026-12-20-standard"], by_model: [],
};

describe("Расход токенов", () => {
  test("подпись находится возле действий и не теряется при сворачивании", async () => {
    const text = "Длинный ответ модели. ".repeat(150);
    const { user } = renderWithProviders(<MessageBubble role="llm" text={text} tokenUsage={usage} defaultExpanded />);
    expect(screen.getByLabelText("Токены и условная стоимость запуска")).toHaveTextContent("≈ $0.0345");
    expect(screen.getByRole("button", {name: "Копировать"})).toBeInTheDocument();
    await user.click(screen.getByRole("button", {name: "Свернуть"}));
    expect(screen.getByLabelText("Токены и условная стоимость запуска")).toHaveTextContent("вых");
  });

  test("старое сообщение без измерений не выглядит бесплатным", () => {
    renderWithProviders(<MessageBubble role="llm" text="Ответ" tokenUsage={null} />);
    const badge = screen.getByLabelText("Токены и условная стоимость запуска");
    expect(badge).toHaveTextContent("вх —");
    expect(badge).not.toHaveTextContent("$0");
  });

  test("подробности отделяют кэш и рассуждения, не прибавляя их второй раз", () => {
    renderWithProviders(<TokenUsageDetails usage={usage} />);
    const details = screen.getByRole("region", {name: "Расход этого запуска"});
    expect(within(details).getByText("12 000", {exact: false})).toBeInTheDocument();
    expect(details).toHaveTextContent("входит во входящие");
    expect(details).toHaveTextContent("входят в исходящие");
    expect(details).toHaveTextContent("не списание с подписки");
  });

  test("неполные измерения явно помечены", () => {
    renderWithProviders(<TokenUsageDetails usage={{...usage, measured_turns: 1, priced_turns: 0, cost_usd: null}} />);
    expect(screen.getByText(/Токены записаны/)).toHaveTextContent("1 из 2");
  });

  test("для оценки по тексту показывает доллары и способ расчёта", () => {
    renderWithProviders(<TokenUsageDetails usage={{...usage, cost_source: "text_estimate", cost_usd: "0.0012", measured_turns: 0}} />);
    expect(screen.getByRole("region", {name: "Расход этого запуска"})).toHaveTextContent("≈ $0.0012");
    expect(screen.getByText(/по объёму доступного текста/)).toBeInTheDocument();
  });

  test("статистика показывает число запусков, среднее и область задачи", async ({ api }) => {
    const stats = {runs: 5, successful_runs: 3, failed_runs: 2, measured_runs: 2, priced_runs: 2,
      totals: usage, average_input_tokens: 6000, average_output_tokens: 750, average_cost_usd: "0.01725"};
    api.respond("GET /nodes/n1/usage", {all_time: stats, task: {...stats, runs: 2}});
    renderWithProviders(<NodeUsagePanel nodeId="n1" taskId="t1" />);
    expect(await screen.findByRole("region", {name: "Нода · все запуски"})).toHaveTextContent("5");
    expect(screen.getByRole("region", {name: "Нода в этой задаче"})).toBeInTheDocument();
    expect(screen.getAllByText(/включая приблизительные оценки/)).toHaveLength(2);
    expect(api.queriesOf("GET /nodes/n1/usage")[0]).toEqual({task_id: "t1"});
  });

  test("микросуммы и отсутствие цены не превращаются в ноль", () => {
    expect(tokenCost("0.0000001")).toBe("< $0.0001");
    expect(tokenCost(null)).toBe("—");
    expect(tokenCost("not-a-number")).toBe("—");
  });
});
