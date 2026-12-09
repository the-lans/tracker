import { useEffect, useRef } from "react";
import { toast } from "sonner";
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
    const icon = document.querySelector<HTMLLinkElement>('link[rel="icon"]');
    const href = icon?.getAttribute("href");
    const clear = () => {
      document.title = title;
      if (icon && href !== null && href !== undefined) icon.setAttribute("href", href);
    };
    const acknowledge = () => {
      if (document.visibilityState === "visible" && document.hasFocus()) clear();
    };
    document.addEventListener("visibilitychange", acknowledge);
    window.addEventListener("focus", acknowledge);
    document.addEventListener("pointerdown", acknowledge);
    document.addEventListener("keydown", acknowledge);
    return () => {
      clear();
      document.removeEventListener("visibilitychange", acknowledge);
      window.removeEventListener("focus", acknowledge);
      document.removeEventListener("pointerdown", acknowledge);
      document.removeEventListener("keydown", acknowledge);
    };
  }, [task?.id]);

  useEffect(() => {
    if (!task) return;
    const old = previous.current;
    previous.current = { id: task.id, status: task.status };
    if (!old || old.id !== task.id || old.status === task.status) return;
    const message = messages[task.status];
    if (!message) return;
    toast(message, { description: `${task.code}: ${task.title}`, id: `task-state-${task.id}` });
    document.title = `${task.code} — ${message}`;
    document.querySelector<HTMLLinkElement>('link[rel="icon"]')?.setAttribute("href", "/favicon-unread.svg");
  }, [task]);
}
