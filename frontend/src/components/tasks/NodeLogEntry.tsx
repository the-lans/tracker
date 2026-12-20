import { AgentActivity } from "@/components/tasks/AgentActivity";
import { useState } from "react";
import { Maximize2 } from "lucide-react";
import { MessageBubble } from "@/components/tasks/MessageBubble";
import { promptKindOf } from "@/components/tasks/messageKinds";
import { describeUserInput, turnOutputOf } from "@/lib/userInput";
import { NodeOutputSheet } from "@/components/tasks/NodeOutputSheet";
import { ScriptOutputBlock } from "@/components/tasks/ScriptOutputBlock";
import { DecisionWidget } from "@/components/tasks/DecisionWidget";
import { LlmSwitchNotice } from "@/components/tasks/LlmSwitchNotice";
import { REASONING_EFFORT_LABEL } from "@/lib/labels";
import { NodeLogStatus, NodeLogTriggerType, type NodeLog } from "@/lib/types";

/** Метка источника реплики: ручной запуск (раздел 8.2), пересказ для
 * дочерней задачи и саммари родителя (раздел 3.1), автообработка конфликта
 * ребейза (раздел 14) — пайплайновая запись без ноды. */
function sourceLabelOf(log: NodeLog): string | undefined {
  if (log.trigger_type === NodeLogTriggerType.FREEFORM_MANUAL) return "Отправлено вручную";
  if (log.trigger_type === NodeLogTriggerType.LIBRARY_MANUAL) return "Промт из библиотеки";
  if (log.trigger_type === NodeLogTriggerType.SUMMARY_FOR_CHILD) return "Пересказ для дочерней задачи";
  if (log.trigger_type === NodeLogTriggerType.PARENT_SUMMARY) return "Саммари родительской задачи";
  if (log.trigger_type === NodeLogTriggerType.PIPELINE && log.node_id === null) {
    return "Разрешение конфликта ребейза";
  }
  return undefined;
}

/** Подпись ответа, собранного до остановки или сбоя хода (раздел 15.2). */
const INTERRUPTED_OUTPUT_CAPTION: Partial<Record<NodeLogStatus, string>> = {
  [NodeLogStatus.STOPPED]: "Вывод модели до остановки",
  [NodeLogStatus.FAILED]: "Вывод модели до сбоя",
};

/** Раздел 15.2: подпись ответа — аккаунт, модель и уровень рассуждений обращения. */
function routeCaptionOf(log: NodeLog, accountLabel: string | undefined): string | null {
  if (log.llm_model === null) return null;
  const effort = log.reasoning_effort ? REASONING_EFFORT_LABEL[log.reasoning_effort] : null;
  return [accountLabel, log.llm_model, effort].filter(Boolean).join(" · ");
}

export function NodeLogEntry({
  taskId,
  log,
  title,
  streamedText,
  isAgentTurn = false,
  accountLabel,
  injectedPrompts = [],
}: {
  taskId: string;
  log: NodeLog;
  title?: string;
  streamedText?: string;
  /** Запись — ход агента (промт, слэш-команда, план), а не скрипт или очистка контекста. */
  isAgentTurn?: boolean;
  /** Пометка аккаунта обращения (`log.llm_account_id`). */
  accountLabel?: string;
  /** Промты, влитые в этот ход (раздел 7.3): между промтом ноды и ответом модели. */
  injectedPrompts?: NodeLog[];
}) {
  const [outputOpen, setOutputOpen] = useState(false);
  // Раздел 15.2: служебная реплика помечена источником — один раз, в заголовке записи.
  const source = sourceLabelOf(log);
  const heading = source ? [source, title].filter(Boolean).join(" · ") : (title ?? "Нода пайплайна");
  const pendingCompletion = isAgentTurn && log.status === NodeLogStatus.SUCCESS && log.llm_output_text === null && log.activity_expected_events == null;
  const effectiveLog = pendingCompletion && streamedText !== undefined ? { ...log, status: NodeLogStatus.RUNNING } : log;
  const isScript = log.script_stdout !== null || log.script_exit_code !== null;
  const isAwaitingDecision = log.status === NodeLogStatus.AWAITING_DECISION;
  const isSummaryNote =
    log.trigger_type === NodeLogTriggerType.PARENT_SUMMARY && log.llm_output_text === null;
  const userInput =
    !isAwaitingDecision && log.user_input_text ? describeUserInput(log) : null;
  const { before, after, generating, liveAfterDecision, keepExpanded } = turnOutputOf(
    effectiveLog,
    streamedText,
    isAgentTurn,
  );

  const routeCaption = routeCaptionOf(log, accountLabel);
  // Ответ «появился», когда ход завершён: пока он генерируется или ждёт решения, времени нет.
  const answerTime = generating ? null : log.finished_at;
  // Остановка пользователем или сбой: ответ, собранный до них, — отдельным сообщением после ошибки.
  const interruptedCaption = INTERRUPTED_OUTPUT_CAPTION[log.status];
  const interruptedOutput =
    interruptedCaption && !isSummaryNote ? (log.llm_output_text ?? "").trim() : "";
  const showTurnOutput = !interruptedOutput;

  return (
    <div className="flex flex-col gap-3">
      {log.llm_switch_reason && (
        <LlmSwitchNotice
          accountLabel={accountLabel ?? "—"}
          model={log.llm_model}
          reason={log.llm_switch_reason}
          compacted={log.llm_context_compacted}
        />
      )}
      <div className="flex items-center justify-between gap-2 text-caption font-bold text-text-3">
        <span className="min-w-0 truncate" title={heading}>
          {heading}
          {routeCaption && (
            <span className="ml-2 font-normal" aria-label="Аккаунт, модель и уровень">
              {routeCaption}
            </span>
          )}
        </span>
        <button
          type="button"
          onClick={() => setOutputOpen(true)}
          className="touch-hit inline-flex shrink-0 items-center gap-1 hover:text-text-2"
        >
          <Maximize2 className="size-3" /> Полный вывод
        </button>
      </div>
      <NodeOutputSheet
        taskId={taskId}
        log={log}
        title={heading}
        open={outputOpen}
        onOpenChange={setOutputOpen}
      />
      {log.rendered_prompt && !isScript && (
        <MessageBubble
          role="user"
          text={log.rendered_prompt}
          kind={promptKindOf(log)}
          timestamp={log.started_at}
        />
      )}
      {isScript && <ScriptOutputBlock stdout={log.script_stdout} exitCode={log.script_exit_code} />}
      {injectedPrompts.map((injected) => (
        <MessageBubble
          key={injected.id}
          role="user"
          text={injected.rendered_prompt ?? ""}
          kind={promptKindOf(injected)}
          timestamp={injected.started_at}
        />
      ))}
      {isAgentTurn && (log.status === NodeLogStatus.RUNNING || pendingCompletion) && (
        <AgentActivity taskId={taskId} nodeLogId={log.id} status={pendingCompletion ? NodeLogStatus.RUNNING : log.status} />
      )}
      {showTurnOutput && before && (
        <MessageBubble
          role="llm"
          text={before}
          tokenUsage={log.token_usage ?? null}
          streaming={generating && !liveAfterDecision}
          defaultExpanded={keepExpanded}
          timestamp={answerTime}
        />
      )}
      {isAwaitingDecision && <DecisionWidget taskId={taskId} log={log} />}
      {!isAwaitingDecision && log.pending_plan_text && log.status === NodeLogStatus.SUCCESS && (
        <MessageBubble role="llm" kind="plan" text={`План принят.\n\n${log.pending_plan_text}`} />
      )}
      {userInput && (
        <MessageBubble
          role={userInput.automatic ? "llm" : "user"}
          kind={userInput.automatic ? "plan" : "decision"}
          text={userInput.text}
        />
      )}
      {showTurnOutput && after && (
        <MessageBubble
          role="llm"
          text={after}
          tokenUsage={log.token_usage ?? null}
          streaming={liveAfterDecision}
          defaultExpanded={keepExpanded}
          timestamp={answerTime}
        />
      )}
      {/* Пометка «саммари недоступно» сама объясняет себя — без общей ошибки. */}
      {log.status === NodeLogStatus.FAILED && !isSummaryNote && (
        <MessageBubble
          role="llm"
          danger
          tokenUsage={interruptedOutput ? undefined : log.token_usage ?? null}
          text={[`Ошибка выполнения (попытка ${log.attempt_number})`, log.error_message]
            .filter(Boolean)
            .join(": ")}
          timestamp={log.finished_at}
        />
      )}
      {log.status === NodeLogStatus.STOPPED && (
        <MessageBubble
          role="llm"
          danger
          kind="stopped"
          tokenUsage={interruptedOutput ? undefined : log.token_usage ?? null}
          text={log.error_message ?? "Остановлено пользователем"}
          timestamp={log.finished_at}
        />
      )}
      {interruptedOutput && (
        <MessageBubble
          role="llm"
          kind="partial"
          tokenUsage={log.token_usage ?? null}
          caption={interruptedCaption}
          text={interruptedOutput}
          defaultExpanded={keepExpanded}
          timestamp={log.finished_at}
        />
      )}
    </div>
  );
}
