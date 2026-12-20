import { ChatActivity } from "./ChatActivity";
import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Maximize2, RotateCcw } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { MessageTime } from "@/components/common/feedback/MessageTime";
import { MessageBubble } from "@/components/common/feedback/MessageBubble";
import { ConversationOutputSheet, type OutputSection } from "@/components/common/dialogs/ConversationOutputSheet";
import { TokenUsageDetails } from "@/components/common/feedback/TokenUsage";
import type { TokenUsageSummary } from "@/lib/tokenUsage";

export interface DiscussionMessage {
  token_usage?: TokenUsageSummary | null;
  parent_generation_id?: string | null; id: string; created_at?: string; author: string; content: string; local_prompt?: string | null;
  local_status?: string | null; local_error?: string | null; rendered_prompt?: string | null;
}

export function LocalDiscussion({ chatId, message, followups = [], onRetry, retryDisabled = false }: { chatId?: string; message: DiscussionMessage; followups?: DiscussionMessage[]; onRetry?: () => void; retryDisabled?: boolean }) {
  const [open, setOpen] = useState(false);
  const pending = ["queued", "running", "awaiting_limit", "stopping"].includes(message.local_status ?? "");
  const hasFollowupAnswers = followups.some(item => Boolean(item.content));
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
    {message.content && hasFollowupAnswers && <MessageBubble role="llm" text={message.content} tokenUsage={message.token_usage ?? null} />}
    {followups.map(item => <LocalDiscussion key={item.id} message={item} />)}
    {message.parent_generation_id && ["queued", "injecting", "injected", "running"].includes(message.local_status ?? "") && !message.content && !message.local_error && <p role="status" className="text-small text-text-3">
      {message.local_status === "injected" ? "Передано модели в текущий поток" : message.local_status === "injecting" ? "Проверяем доставку модели…" : message.local_status === "running" ? "Выполняется в текущем потоке…" : message.local_status === "queued" ? "В очереди текущего потока" : null}
    </p>}
    {pending && !message.parent_generation_id && chatId && <ChatActivity chatId={chatId} generationId={message.id} active />}
    {pending && !message.parent_generation_id && <MessageBubble role="llm" text="" thinking
      caption={message.local_status === "stopping" ? "Останавливаем генерацию…" : message.local_status === "awaiting_limit" ? "Ожидание лимита" : undefined} />}
    {message.local_status === "stopped" && <p role="status" className="text-small text-text-3">Генерация остановлена пользователем</p>}
    {message.content && !hasFollowupAnswers && <MessageBubble role="llm" text={message.content} tokenUsage={message.token_usage ?? null} />}
    {message.local_error && <MessageBubble role="llm" text={message.local_error} danger />}
    {["failed", "stopped"].includes(message.local_status ?? "") && message.local_prompt?.trim() && onRetry && <div>
      <Button size="compact" variant="secondary" disabled={retryDisabled} onClick={onRetry}>
        <RotateCcw aria-hidden="true" /> Повторить запрос
      </Button>
    </div>}
    <ConversationOutputSheet sections={sections} title="Локальное обсуждение" filename={`chat-discussion-${message.id}.md`}
      metadata={<div className="mt-3"><TokenUsageDetails usage={message.token_usage} /></div>}
      open={open} onOpenChange={setOpen}>{chatId && open && <ChatActivity chatId={chatId} generationId={message.id} active={pending} history />}</ConversationOutputSheet>
  </div>;
}
