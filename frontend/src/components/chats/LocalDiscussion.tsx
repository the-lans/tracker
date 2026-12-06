import { ChatActivity } from "./ChatActivity";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Maximize2, RotateCcw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { MessageTime } from "@/components/common/feedback/MessageTime";
import { MessageBubble } from "@/components/common/feedback/MessageBubble";
import { ConversationOutputSheet, type OutputSection } from "@/components/common/dialogs/ConversationOutputSheet";

export interface DiscussionMessage {
  id: string; created_at?: string; author: string; content: string; local_prompt?: string | null;
  local_status?: string | null; local_error?: string | null; rendered_prompt?: string | null;
}

export function LocalDiscussion({ chatId, message, onRetry, retryDisabled = false }: { chatId?: string; message: DiscussionMessage; onRetry?: () => void; retryDisabled?: boolean }) {
  const [open, setOpen] = useState(false);
  const pending = ["queued", "running", "awaiting_limit"].includes(message.local_status ?? "");
  const sections: OutputSection[] = [{title: "Промт", text: message.local_prompt ?? "", view: "plain"}];
  if (message.rendered_prompt) sections.push({title: "Полный запрос к модели", text: message.rendered_prompt, view: "plain", collapsed: true});
  if (message.content) sections.push({title: "Ответ LLM", text: message.content, view: "agent"});
  if (message.local_error) sections.push({title: "Ошибка", text: message.local_error, view: "plain"});
  return <div className="@container flex min-w-0 flex-col gap-3" aria-label="Локальное обсуждение">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <Badge tone="neutral">Только в Tracker</Badge>
      <button type="button" className="touch-hit inline-flex items-center gap-1 text-caption text-text-3"
        onClick={() => setOpen(true)}><Maximize2 className="size-3" /> Полный вывод</button>
    </div>
    <MessageBubble role="user" text={message.local_prompt ?? ""} caption={<span className="flex flex-wrap items-center gap-2">{message.author}<MessageTime value={message.created_at} /></span>} />
    {pending && chatId && <ChatActivity chatId={chatId} generationId={message.id} active />}
    {pending && <MessageBubble role="llm" text="" thinking
      caption={message.local_status === "awaiting_limit" ? "Ожидание лимита" : undefined} />}
    {message.content && <MessageBubble role="llm" text={message.content} />}
    {message.local_error && <MessageBubble role="llm" text={message.local_error} danger />}
    {message.local_status === "failed" && message.local_prompt?.trim() && onRetry && <div>
      <Button size="compact" variant="secondary" disabled={retryDisabled} onClick={onRetry}>
        <RotateCcw aria-hidden="true" /> Повторить запрос
      </Button>
    </div>}
    <ConversationOutputSheet sections={sections} title="Локальное обсуждение" filename={`chat-discussion-${message.id}.md`}
      open={open} onOpenChange={setOpen}>{chatId && open && <ChatActivity chatId={chatId} generationId={message.id} active={pending} history />}</ConversationOutputSheet>
  </div>;
}
