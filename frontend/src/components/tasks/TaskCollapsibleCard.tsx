import type { ReactNode } from "react";
import { StoredTaskCollapsibleCard } from "./StoredTaskCollapsibleCard";
import { useAuth } from "@/hooks/useAuth";

interface Props {
  taskId: string;
  section: string;
  title: string;
  actions?: ReactNode;
  children: ReactNode;
}

/** Состояние обзора независимо для пользователя, задачи и каждого блока. */
export function TaskCollapsibleCard(props: Props) {
  const { user } = useAuth();
  const storageKey = `tracker.task-card:${user?.id ?? "anonymous"}:${props.taskId}:${props.section}`;
  return <StoredTaskCollapsibleCard key={storageKey} {...props} storageKey={storageKey} />;
}
