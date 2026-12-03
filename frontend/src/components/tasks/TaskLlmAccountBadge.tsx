import { LlmAccountBadge } from "@/components/common/feedback/LlmAccountBadge";
import type { Task } from "@/lib/types";

export function TaskLlmAccountBadge({ task }: { task: Task }) {
  return <LlmAccountBadge accountId={task.current_llm_account_id ?? task.llm_account_id} />;
}
