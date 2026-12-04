import { cn } from "@/lib/utils";

export interface MessageTextPart {
  text: string;
  user_id?: string | null;
  is_self?: boolean;
}

/** Упоминания выделяются по Slack ID, независимо от совпадений имён. */
export function MessageText({ content, parts, editing = false }: { content: string; parts?: MessageTextPart[]; editing?: boolean }) {
  return <p className="whitespace-pre-wrap break-words text-sm">
    {parts?.length ? parts.map((part, index) => part.user_id ? (
      <span key={index} title={part.is_self ? "Упоминание вас" : undefined}
        className={cn("rounded", !editing && "px-0.5 py-px", part.is_self
          ? "bg-warning-tint text-warning-text" : "bg-info-tint text-info-text")}>
        {part.text}
      </span>
    ) : part.text) : content}
  </p>;
}
