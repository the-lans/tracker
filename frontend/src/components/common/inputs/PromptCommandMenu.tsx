import { useLayoutEffect, useRef } from "react";
import type { TaskCommand } from "@/hooks/useTaskCommands";

/** Общий список команд для поля задачи и локального чата. */
export function PromptCommandMenu({ id, commands, selected, loading, error, onChoose }: {
  id: string; commands: TaskCommand[]; selected: number; loading: boolean; error: boolean;
  onChoose: (command: TaskCommand) => void;
}) {
  const menu = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    menu.current?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest" });
  }, [selected, commands]);
  return <div ref={menu} id={id} role="listbox" aria-label="Команды библиотеки"
    className="max-h-[min(15rem,35dvh)] overflow-y-auto rounded-md border border-border bg-surface">
    {error && <p className="p-3 text-small text-text-3">Не удалось загрузить команды. Можно повторить поиск или отправку.</p>}
    {loading && <p className="p-3 text-small text-text-3">Загрузка команд…</p>}
    {!error && !loading && commands.length === 0 && <p className="p-3 text-small text-text-3">Нет подходящих команд библиотеки.</p>}
    {commands.map((command, index) => <button key={command.id} type="button" role="option"
      id={`${id}-${index}`} aria-selected={index === selected}
      className={`flex w-full min-w-0 flex-col p-3 text-left [overflow-wrap:anywhere] ${index === selected ? "bg-surface-2" : ""}`}
      onPointerDown={(event) => event.preventDefault()} onClick={() => onChoose(command)}>
      <span className="font-bold">/{command.slash_name} <span className="font-normal text-text-3">{command.argument_hint}</span></span>
      <span className="text-small text-text-3">{command.node_type === "script" ? "Скрипт" : "Промт"} · {command.description || command.name}</span>
    </button>)}
    {commands.length === 50 && <p className="p-3 text-small text-text-3">Показаны первые 50 команд. Уточните имя.</p>}
  </div>;
}
