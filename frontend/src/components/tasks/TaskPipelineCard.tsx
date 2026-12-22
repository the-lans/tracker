import { Plus } from "lucide-react";
import { Button } from "@/components/ui/button";
import { TaskCollapsibleCard } from "@/components/tasks/TaskCollapsibleCard";
import { TaskNodesCard } from "@/components/tasks/TaskNodesCard";
import type { NodeLog, Task } from "@/lib/types";
import { isPreLaunch } from "@/lib/taskStatusTransitions";

/** Ноды пайплайна задачи или выбор пайплайна, пока он не привязан (раздел 13.1). */
export function TaskPipelineCard({
  task,
  nodeLogs,
  onChoosePipeline,
}: {
  task: Task;
  nodeLogs: NodeLog[];
  onChoosePipeline: () => void;
}) {
  if (task.pipeline_id) {
    return <TaskNodesCard task={task} nodeLogs={nodeLogs} onChangePipeline={onChoosePipeline} />;
  }
  return (
    <TaskCollapsibleCard taskId={task.id} section="nodes" title="Ноды пайплайна">
      <div className="mb-2 text-body text-text-2">Пайплайн не выбран</div>
      {isPreLaunch(task.status) && (
        <Button size="sm" variant="secondary" onClick={onChoosePipeline}>
          <Plus className="size-4" />
          Выбрать пайплайн
        </Button>
      )}
    </TaskCollapsibleCard>
  );
}
