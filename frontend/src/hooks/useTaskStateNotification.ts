import { useEffect, useRef } from "react";
import { toast } from "sonner";
import { TASK_STATUS_META } from "@/components/tasks/taskStatusMeta";
import { type Task, TaskStatus } from "@/lib/types";

const messages: Partial<Record<TaskStatus, string>> = {
  [TaskStatus.PAUSED]: "Задача приостановлена",
  [TaskStatus.PLAN_REVIEW]: "План ожидает решения",
  [TaskStatus.AWAITING_INPUT]: "Задача ожидает ответа",
  [TaskStatus.AWAITING_LIMIT]: "Задача ожидает доступного лимита",
  [TaskStatus.REBASE_CONFLICT]: "Требуется разрешить конфликт",
  [TaskStatus.DONE]: "Задача выполнена",
  [TaskStatus.FAILED]: "Задача завершилась с ошибкой",
};

/** Отмечает новые изменения, а не статус при первоначальном открытии задачи. */
export function useTaskStateNotification(task: Task | undefined) {
  const previous = useRef<{ id: string; status: TaskStatus } | undefined>(undefined);
  useEffect(() => {
    const title = document.title;
    const existing = document.querySelector<HTMLLinkElement>('link[rel~="icon"]');
    const icon = existing ?? document.createElement("link");
    const original = icon.cloneNode(true) as HTMLLinkElement;
    if (!existing) {
      icon.rel = "icon";
      document.head.append(icon);
    }
    const clear = () => {
      document.title = title;
      for (const name of ["href", "type", "sizes"]) {
        const value = original.getAttribute(name);
        if (value === null) icon.removeAttribute(name);
        else icon.setAttribute(name, value);
      }
    };
    const acknowledge = () => {
      if (document.visibilityState === "visible") clear();
    };
    document.addEventListener("pointerdown", acknowledge);
    document.addEventListener("keydown", acknowledge);
    return () => {
      clear();
      if (!existing) icon.remove();
      document.removeEventListener("pointerdown", acknowledge);
      document.removeEventListener("keydown", acknowledge);
    };
  }, [task?.id]);

  useEffect(() => {
    if (!task) return;
    const old = previous.current;
    previous.current = { id: task.id, status: task.status };
    if (!old || old.id !== task.id || old.status === task.status) return;
    const message = messages[task.status] ?? `Статус задачи: ${TASK_STATUS_META[task.status].label}`;
    toast(message, {
      description: `${task.code}: ${task.title}`,
      classNames: { description: "line-clamp-2 break-words" },
      id: `task-state-${task.id}`,
    });
    document.title = `${task.code} — ${message}`;
    const icon = document.querySelector<HTMLLinkElement>('link[rel~="icon"]');
    if (icon) {
      icon.type = "image/png";
      icon.sizes = "32x32";
      icon.href = "/favicon-unread.png";
    }
  }, [task]);
}
