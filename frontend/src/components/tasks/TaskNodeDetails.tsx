import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import type { NodeItem, NodeLog, TaskNodeItem } from "@/lib/types";
import { NodeUsagePanel } from "./NodeUsagePanel";
import { ConversationOutputSheet } from "@/components/common/dialogs/ConversationOutputSheet";

export function TaskNodeDetails({ taskId, node, logs, onClose }: {
  taskId: string; node: TaskNodeItem; logs: NodeLog[]; onClose: () => void;
}) {
  const { data } = useQuery({
    queryKey: ["node-prompt-view", node.node_id],
    queryFn: async () => {
      const current = await api.get<NodeItem>(`/nodes/${node.node_id}`);
      return current.library_node_id ? api.get<NodeItem>(`/nodes/${current.library_node_id}`) : current;
    },
    enabled: !node.is_custom,
  });
  const executed = [...logs].reverse().find(log => log.node_id === node.node_id && log.rendered_prompt)?.rendered_prompt;
  const text = executed ?? node.prompt_template ?? node.command_invocation ?? data?.prompt_template ?? data?.command_invocation ?? data?.script_content;
  return <ConversationOutputSheet title={node.name} open onOpenChange={open => !open && onClose()}
    filename={`node-${node.node_id}.md`} sections={text ? [{title: executed ? "Последний выполненный промт" : "Промт", text, view: "plain"}] : []}
    metadata={<div className="mt-3"><NodeUsagePanel nodeId={node.node_id} taskId={taskId} /></div>} />;
}
