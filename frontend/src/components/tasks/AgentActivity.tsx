import { useAgentActivity } from "@/hooks/useAgentActivity";
import { AgentActivityView } from "@/components/common/feedback/AgentActivityView";
import { NodeLogStatus } from "@/lib/types";

export function AgentActivity({ taskId, nodeLogId, status, history = false }: {
  taskId: string; nodeLogId: string; status: NodeLogStatus; history?: boolean;
}) {
  const query = useAgentActivity(taskId, nodeLogId);
  return <AgentActivityView data={query.data} isError={query.isError} isLoading={query.isLoading} status={status} history={history} />;
}
