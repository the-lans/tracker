import { AgentActivityView } from "@/components/common/feedback/AgentActivityView";
import { useAgentActivity } from "@/hooks/useAgentActivity";
import { NodeLogStatus } from "@/lib/types";

export function ChatActivity({ chatId, generationId, active = false, history = false }: {
  chatId: string; generationId: string; active?: boolean; history?: boolean;
}) {
  const query = useAgentActivity(chatId, generationId, true, `/chats/${chatId}/activity/${generationId}`);
  return <AgentActivityView data={query.data} isError={query.isError} isLoading={query.isLoading}
    status={active ? NodeLogStatus.RUNNING : NodeLogStatus.SUCCESS} history={history} />;
}
