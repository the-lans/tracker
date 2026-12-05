import { screen } from "@testing-library/react";
import { describe, expect } from "vitest";
import { NodeLogEntry } from "@/components/tasks/NodeLogEntry";
import {
  LlmSwitchReason,
  NodeLogStatus,
  NodeLogTriggerType,
  ReasoningEffort,
  type NodeLog,
} from "@/lib/types";
import { makeNodeLog, PLAN_OPTIONS } from "@/test/factories";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

const PLAN = "1. Добавить кнопку\n2. Написать тесты";

function renderEntry(
  log: Partial<NodeLog>,
  {
    title,
    streamedText,
    isAgentTurn,
    accountLabel,
    injectedPrompts,
  }: {
    title?: string;
    streamedText?: string;
    isAgentTurn?: boolean;
    accountLabel?: string;
    injectedPrompts?: NodeLog[];
  } = {},
) {
  return renderWithProviders(
    <NodeLogEntry
      taskId="t1"
      log={makeNodeLog(log)}
      title={title}
      streamedText={streamedText}
      isAgentTurn={isAgentTurn}
      accountLabel={accountLabel}
      injectedPrompts={injectedPrompts}
    />,
  );
}

/** Части текста в контейнере идут в этом порядке. */
function expectOrder(container: HTMLElement, order: string[]) {
  const text = container.textContent ?? "";
  const positions = order.map((part) => text.indexOf(part));
  expect(positions.every((position) => position >= 0)).toBe(true);
  expect(positions).toEqual([...positions].sort((a, b) => a - b));
}

const QUESTION = {
  decision_output_offset: 7,
  pending_question: "Какую базу?",
  pending_options: [
    { id: "0", label: "main" },
    { id: "1", label: "dev" },
  ],
};

describe("NodeLogEntry", () => {
  describe("заголовок записи", () => {
    test.for([
      { trigger: NodeLogTriggerType.PIPELINE, nodeId: "n1", heading: "Реализация" },
      { trigger: NodeLogTriggerType.PIPELINE, nodeId: null, heading: "Разрешение конфликта ребейза · Реализация" },
      { trigger: NodeLogTriggerType.FREEFORM_MANUAL, nodeId: null, heading: "Отправлено вручную · Реализация" },
      { trigger: NodeLogTriggerType.LIBRARY_MANUAL, nodeId: "l1", heading: "Промт из библиотеки · Реализация" },
      { trigger: NodeLogTriggerType.SUMMARY_FOR_CHILD, nodeId: null, heading: "Пересказ для дочерней задачи · Реализация" },
      { trigger: NodeLogTriggerType.PARENT_SUMMARY, nodeId: null, heading: "Саммари родительской задачи · Реализация" },
    ])("$trigger, нода $nodeId → «$heading»", ({ trigger, nodeId, heading }) => {
      renderEntry({ trigger_type: trigger, node_id: nodeId }, { title: "Реализация" });

      expect(screen.getByTitle(heading)).toHaveTextContent(heading);
    });

    test("без названия — «Нода пайплайна»", () => {
      renderEntry({});

      expect(screen.getByTitle("Нода пайплайна")).toBeInTheDocument();
    });
  });

  describe("решение пользователя в ответе", () => {
    test("отдельный финальный ответ SDK расположен после решения при нормализованном смещении", () => {
      const { container } = renderEntry({
        ...QUESTION, status: NodeLogStatus.SUCCESS, activity_expected_events: 8,
        decision_output_offset: 0, llm_output_text: "Финальный ответ", user_input_text: "0",
      });
      expectOrder(container, ["main", "Финальный ответ"]);
    });

    test.for([
      { offset: 7, order: ["Уточню.", "main", "Берём базу."] },
      { offset: null, order: ["Уточню.", "Берём базу.", "main"] },
    ])("смещение $offset → порядок $order", ({ offset, order }) => {
      const { container } = renderEntry({
        llm_output_text: "Уточню.\n\nБерём базу.",
        decision_output_offset: offset,
        user_input_text: "0",
        pending_question: "Какую базу?",
        pending_options: [
          { id: "0", label: "main" },
          { id: "1", label: "dev" },
        ],
      });

      expectOrder(container, order);
    });

    test("ждёт решения — текст до вопроса уже виден над виджетом", () => {
      const { container } = renderEntry(
        { ...QUESTION, status: NodeLogStatus.AWAITING_DECISION },
        { streamedText: "Уточню." },
      );

      expectOrder(container, ["Уточню.", "Какую базу?"]);
      expect(screen.queryByText("генерируется…")).not.toBeInTheDocument();
    });

    test("после ответа продолжение потока — ниже решения", () => {
      const { container } = renderEntry(
        { ...QUESTION, status: NodeLogStatus.RUNNING, user_input_text: "0" },
        { streamedText: "Уточню.\n\nБерём базу." },
      );

      expectOrder(container, ["Уточню.", "main", "Берём базу.", "генерируется…"]);
    });
  });

  describe("поток ответа", () => {
    test.for([
      { isAgentTurn: true, streamedText: undefined },
      { isAgentTurn: false, streamedText: undefined },
      { isAgentTurn: true, streamedText: "Добавляю" },
    ])("ход агента $isAgentTurn, поток «$streamedText» → блок активности", ({ isAgentTurn, streamedText }) => {
      renderEntry({ status: NodeLogStatus.RUNNING }, { isAgentTurn, streamedText });

      expect(screen.queryByRole("region", { name: "Активность агента" }) !== null).toBe(isAgentTurn);
      expect(screen.queryByText("думает…")).not.toBeInTheDocument();
    });

    test("служебный прогресс расположен перед ответом модели", () => {
      const { container } = renderEntry(
        { ...QUESTION, status: NodeLogStatus.RUNNING, user_input_text: "0" },
        { streamedText: "Уточню.", isAgentTurn: true },
      );

      expectOrder(container, ["Активность агента", "Уточню.", "main"]);
      expect(screen.queryByText("думает…")).not.toBeInTheDocument();
    });

    test.for([
      { streamedText: "Начало", collapsed: false },
      { streamedText: undefined, collapsed: true },
    ])("итог после потока «$streamedText» → свёрнут: $collapsed", ({ streamedText, collapsed }) => {
      renderEntry({ status: NodeLogStatus.SUCCESS, llm_output_text: "Длинный ответ. ".repeat(40) }, { streamedText });

      expect(screen.queryByRole("button", { name: /Показать полностью/ }) !== null).toBe(collapsed);
    });
  });

  describe("содержимое", () => {
    test("скрипт показывает вывод, а не текст промта", () => {
      const { container } = renderEntry({
        rendered_prompt: "pytest -q",
        script_stdout: "5 passed",
        script_exit_code: 0,
      });

      expect(container).toHaveTextContent("ВЫВОД СКРИПТА");
      expect(container).toHaveTextContent("5 passed");
      expect(container).not.toHaveTextContent("pytest -q");
    });

    test.for([
      { status: NodeLogStatus.RUNNING, output: null, shown: "Добавляю кно", live: true },
      { status: NodeLogStatus.RUNNING, output: "Готово: кнопка добавлена", shown: "Готово: кнопка добавлена", live: false },
      { status: NodeLogStatus.SUCCESS, output: null, shown: null, live: false },
    ])("$status, итог «$output» → видно «$shown»", ({ status, output, shown, live }) => {
      renderEntry({ status, llm_output_text: output }, { streamedText: "Добавляю кно" });

      if (shown) expect(screen.getByText(shown)).toBeInTheDocument();
      if (shown !== "Добавляю кно") expect(screen.queryByText("Добавляю кно")).not.toBeInTheDocument();
      expect(screen.queryByText("генерируется…") !== null).toBe(live);
    });

    test.for([
      { status: NodeLogStatus.FAILED, error: null, text: "Ошибка выполнения (попытка 3)" },
      {
        status: NodeLogStatus.FAILED,
        error: "Превышен таймаут выполнения",
        text: "Ошибка выполнения (попытка 3): Превышен таймаут выполнения",
      },
      { status: NodeLogStatus.STOPPED, error: null, text: "Остановлено пользователем" },
    ])("$status, причина «$error» → «$text»", ({ status, error, text }) => {
      renderEntry({ status, error_message: error, llm_output_text: null, attempt_number: 3 });

      expect(screen.getByText(text)).toBeInTheDocument();
    });

    test("остановка: собранный вывод — отдельным сообщением после ошибки", () => {
      const { container } = renderEntry({
        status: NodeLogStatus.STOPPED,
        llm_output_text: "Прочитал задачу и три связанные.",
      });

      expect(screen.getByText("Вывод модели до остановки")).toBeInTheDocument();
      expect(screen.getAllByText("Прочитал задачу и три связанные.")).toHaveLength(1);
      expectOrder(container, [
        "Остановлено пользователем",
        "Вывод модели до остановки",
        "Прочитал задачу и три связанные.",
      ]);
    });

    test.for([null, "", "  \n "])("остановка без вывода (%j) — только ошибка", (output) => {
      renderEntry({ status: NodeLogStatus.STOPPED, llm_output_text: output });

      expect(screen.getByText("Остановлено пользователем")).toBeInTheDocument();
      expect(screen.queryByText("Вывод модели до остановки")).not.toBeInTheDocument();
    });

    test("сбой: вывод до сбоя — отдельным сообщением после ошибки", () => {
      const { container } = renderEntry({
        status: NodeLogStatus.FAILED,
        error_message: "Превышен таймаут выполнения",
        llm_output_text: "Начал читать задачу.",
        attempt_number: 2,
      });

      expect(screen.getAllByText("Начал читать задачу.")).toHaveLength(1);
      expectOrder(container, [
        "Ошибка выполнения (попытка 2): Превышен таймаут выполнения",
        "Вывод модели до сбоя",
        "Начал читать задачу.",
      ]);
    });

    test("не остановленная запись выводит ответ обычным сообщением", () => {
      renderEntry({ status: NodeLogStatus.SUCCESS, llm_output_text: "Готово." });

      expect(screen.getByText("Готово.")).toBeInTheDocument();
      expect(screen.queryByText("Вывод модели до остановки")).not.toBeInTheDocument();
    });

    test("недоступное саммари родителя — без общей ошибки", () => {
      renderEntry({
        status: NodeLogStatus.FAILED,
        trigger_type: NodeLogTriggerType.PARENT_SUMMARY,
        node_id: null,
        llm_output_text: null,
      });

      expect(screen.queryByText(/Ошибка выполнения/)).not.toBeInTheDocument();
    });
  });

  describe("план и решение", () => {
    test("ждёт решения — виджет решения, без ответа пользователя", () => {
      renderEntry({
        status: NodeLogStatus.AWAITING_DECISION,
        pending_plan_text: PLAN,
        pending_options: PLAN_OPTIONS,
        user_input_text: "revise\nСтарый комментарий",
      });

      expect(screen.getByRole("button", { name: "Принять план и продолжить автоматически" })).toBeInTheDocument();
      expect(screen.queryByText(/Старый комментарий/)).not.toBeInTheDocument();
    });

    test.for([
      { input: "accept_auto", options: [], decision: "План принят автоматически" },
      { input: "accept_default", options: PLAN_OPTIONS, decision: "Принять план, подтверждать каждое действие" },
      { input: "accept_auto\nДобавь логирование", options: PLAN_OPTIONS, decision: "Добавь логирование" },
    ])("принятый план и решение «$input»", ({ input, options, decision }) => {
      const { container } = renderEntry({
        status: NodeLogStatus.SUCCESS,
        pending_plan_text: PLAN,
        pending_options: options,
        user_input_text: input,
      });

      expect(container).toHaveTextContent("План принят.");
      expect(container).toHaveTextContent("Добавить кнопку");
      expect(container).toHaveTextContent(decision);
    });
  });

  describe("аккаунт обращения", () => {
    const ROUTED = {
      llm_account_id: "a2",
      llm_model: "gpt-5.5-codex",
      reasoning_effort: ReasoningEffort.XHIGH,
      llm_output_text: "Готово",
    };

    test("подпись — аккаунт, модель и уровень", () => {
      renderEntry(ROUTED, { title: "Реализация", accountLabel: "Codex — запасной" });

      expect(screen.getByLabelText("Аккаунт, модель и уровень")).toHaveTextContent(
        "Codex — запасной · gpt-5.5-codex · очень высокий",
      );
    });

    test("у скрипта подписи нет", () => {
      renderEntry({ script_stdout: "ok", script_exit_code: 0 });

      expect(screen.queryByLabelText("Аккаунт, модель и уровень")).not.toBeInTheDocument();
    });

    test.for([
      { reason: LlmSwitchReason.THRESHOLD_5H, text: "порог 5-часового окна" },
      { reason: LlmSwitchReason.WINDOW_PLANNED, text: "новое окно лимита по плану" },
      { reason: LlmSwitchReason.WINDOW_BALANCE, text: "более срочное окно лимита" },
      { reason: LlmSwitchReason.WEEK_EXHAUSTED, text: "исчерпан недельный лимит" },
      { reason: LlmSwitchReason.RATE_LIMITED, text: "исчерпан лимит" },
      { reason: LlmSwitchReason.LOGIN_REQUIRED, text: "нужен повторный вход в прежний аккаунт" },
    ])("смена аккаунта ($reason) — строка перед ответом", ({ reason, text }) => {
      const { container } = renderEntry(
        { ...ROUTED, llm_switch_reason: reason },
        { accountLabel: "Codex — запасной" },
      );

      expect(screen.getByRole("note")).toHaveTextContent(
        `Переключено на аккаунт Codex — запасной (gpt-5.5-codex): ${text}`,
      );
      expectOrder(container, ["Переключено на аккаунт", "Готово"]);
    });

    test.for([
      { compacted: true, text: "Переключено на аккаунт Codex — запасной (gpt-5.5-codex): порог 5-часового окна · контекст сессии сжат перед сменой" },
      { compacted: false, text: "Переключено на аккаунт Codex — запасной (gpt-5.5-codex): порог 5-часового окна" },
    ])("сжатие контекста $compacted — отметка в строке смены", ({ compacted, text }) => {
      renderEntry(
        { ...ROUTED, llm_switch_reason: LlmSwitchReason.THRESHOLD_5H, llm_context_compacted: compacted },
        { accountLabel: "Codex — запасной" },
      );

      expect(screen.getByRole("note").textContent?.replace(/\s+/g, " ").trim()).toBe(text);
    });

    test("без смены аккаунта строки нет", () => {
      renderEntry(ROUTED, { accountLabel: "Codex — запасной" });

      expect(screen.queryByRole("note")).not.toBeInTheDocument();
    });
  });

  describe("время реплик", () => {
    const START = new Date(2026, 10, 10, 10, 0).toISOString();
    const FINISH = new Date(2026, 10, 10, 10, 7).toISOString();
    const times = (container: HTMLElement) =>
      Array.from(container.querySelectorAll("time")).map((time) => time.getAttribute("dateTime"));

    test("промт — время начала хода, ответ — время завершения", () => {
      const { container } = renderEntry({
        rendered_prompt: "Промт",
        llm_output_text: "Ответ",
        started_at: START,
        finished_at: FINISH,
      });

      expect(times(container)).toEqual([START, FINISH]);
    });

    test("ответ ещё генерируется — у него времени нет, у промта есть", () => {
      const { container } = renderEntry(
        {
          status: NodeLogStatus.RUNNING,
          rendered_prompt: "Промт",
          llm_output_text: null,
          started_at: START,
          finished_at: null,
        },
        { streamedText: "Пишу ответ", isAgentTurn: true },
      );

      expect(times(container)).toEqual([START]);
    });

    test("остановка и вывод до остановки — время завершения", () => {
      const { container } = renderEntry({
        status: NodeLogStatus.STOPPED,
        llm_output_text: "Собранный вывод",
        started_at: START,
        finished_at: FINISH,
      });

      expect(times(container)).toEqual([FINISH, FINISH]);
    });

    test("ошибка — время завершения", () => {
      const { container } = renderEntry({
        status: NodeLogStatus.FAILED,
        error_message: "Сбой",
        started_at: START,
        finished_at: FINISH,
      });

      expect(times(container)).toEqual([FINISH]);
    });

    test("решение пользователя — без времени", () => {
      const { container } = renderEntry({
        status: NodeLogStatus.SUCCESS,
        user_input_text: "accept_default",
        pending_plan_text: PLAN,
        pending_options: PLAN_OPTIONS,
        started_at: START,
        finished_at: FINISH,
      });

      expect(times(container)).toEqual([]);
    });
  });

  describe("влитые промты", () => {
    test("между промтом ноды и ответом модели", () => {
      const injected = makeNodeLog({
        id: "inj",
        trigger_type: NodeLogTriggerType.FREEFORM_MANUAL,
        rendered_prompt: "ВЛИТОЕ сообщение",
      });
      const { container } = renderEntry(
        { rendered_prompt: "ПРОМТ ноды", llm_output_text: "ОТВЕТ модели" },
        { isAgentTurn: true, injectedPrompts: [injected] },
      );

      expectOrder(container, ["ПРОМТ ноды", "ВЛИТОЕ сообщение", "ОТВЕТ модели"]);
    });
  });
});


test("принятие плана до финального ответа не скрывает поток и активность", ({ api }) => {
  api.respond("GET /tasks/t1/node-logs/log1/activity", {
    node_log_id: "log1", node_status: NodeLogStatus.RUNNING, state: "available",
    truncated: false, last_sequence: 0, next_after: 0, has_more: false, events: [],
  });
  const view = renderEntry({ id: "log1", status: NodeLogStatus.SUCCESS,
    llm_output_text: null, pending_plan_text: "План", user_input_text: "accept_default" },
    { streamedText: "Продолжаю после принятия плана", isAgentTurn: true });
  expect(screen.getByText("Продолжаю после принятия плана")).toBeInTheDocument();
  expect(screen.getByLabelText("Активность агента")).toBeInTheDocument();
  view.rerender(<NodeLogEntry taskId="t1" log={makeNodeLog({ id: "log1", status: NodeLogStatus.SUCCESS,
    llm_output_text: "Итоговый ответ" })} isAgentTurn />);
  expect(screen.queryByLabelText("Активность агента")).not.toBeInTheDocument();
  expect(screen.getByText("Итоговый ответ")).toBeInTheDocument();
});
