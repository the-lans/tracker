import { AgentActivityView } from "@/components/common/feedback/AgentActivityView";
import { useAgentActivity } from "@/hooks/useAgentActivity";
import { NodeLogStatus } from "@/lib/types";

export function ChatActivity({ chatId, generationId, active = false, history = false }: {
  chatId: string; generationId: string; active?: boolean; history?: boolean;
}) {
  const query = useAgentActivity(chatId, generationId, true, `/chats/${chatId}/activity/${generationId}`);
  const status = active ? NodeLogStatus.RUNNING
    : query.data?.node_status === NodeLogStatus.STOPPED ? NodeLogStatus.STOPPED
    : query.data?.node_status === NodeLogStatus.FAILED ? NodeLogStatus.FAILED : NodeLogStatus.SUCCESS;
  return <AgentActivityView data={query.data} isError={query.isError} isLoading={query.isLoading}
    status={status} history={history} />;
}
