import { ConversationOutputSheet, type OutputSection } from "@/components/common/dialogs/ConversationOutputSheet";
import { AgentActivity } from "@/components/tasks/AgentActivity";
import { StatusBadge } from "@/components/ui/status-badge";
import { NODE_LOG_STATUS_LABEL, NODE_LOG_STATUS_TONE, NODE_LOG_TRIGGER_LABEL } from "@/lib/labels";
import { formatDateTime } from "@/lib/utils";
import { describeUserInput } from "@/lib/userInput";
import type { NodeLog } from "@/lib/types";
import { TokenUsageDetails } from "@/components/common/feedback/TokenUsage";
import { NodeUsagePanel } from "./NodeUsagePanel";
type SectionView = OutputSection["view"];

function sectionsOf(log: NodeLog): OutputSection[] {
  const sections: Array<[string, string | null, SectionView]> = [
    ["Промт", log.rendered_prompt, "plain"],
    ["План", log.pending_plan_text, "agent"],
    ["Ответ LLM", log.llm_output_text, "agent"],
    [
      log.script_exit_code === null ? "Вывод скрипта" : `Вывод скрипта (код ${log.script_exit_code})`,
      log.script_stdout,
      "script",
    ],
    ["Ввод пользователя", log.user_input_text ? describeUserInput(log).text : null, "plain"],
  ];
  return sections
    .filter((section): section is [string, string, SectionView] => Boolean(section[1]))
    .map(([title, text, view]) => ({ title, text, view }));
}

export function NodeOutputSheet({taskId, log, title, open, onOpenChange}: {
  taskId: string; log: NodeLog; title: string; open: boolean; onOpenChange: (open: boolean) => void;
}) {
  return <ConversationOutputSheet sections={sectionsOf(log)} title={title}
    filename={`node-log-${log.id}.md`} childrenAfterSections={log.rendered_prompt ? 1 : 0} open={open} onOpenChange={onOpenChange}
    metadata={<><div className="mt-1 flex flex-wrap items-center gap-2 text-meta text-text-3">
      <StatusBadge status={log.status} labels={NODE_LOG_STATUS_LABEL} tones={NODE_LOG_STATUS_TONE} />
      <span>{NODE_LOG_TRIGGER_LABEL[log.trigger_type]}</span><span>попытка {log.attempt_number}</span>
      <span>{formatDateTime(log.started_at)}</span>
    </div><div className="mt-3 space-y-3">
      <TokenUsageDetails usage={log.token_usage} />
      {log.node_id && open && <details><summary className="cursor-pointer text-small font-bold">Статистика всех запусков ноды</summary>
        <div className="mt-2"><NodeUsagePanel nodeId={log.node_id} taskId={taskId} /></div>
      </details>}
    </div></>}>
    {open && <AgentActivity key={log.id} taskId={taskId} nodeLogId={log.id} status={log.status} history />}
  </ConversationOutputSheet>;
}
