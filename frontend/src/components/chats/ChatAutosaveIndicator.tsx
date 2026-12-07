import { useChatComposerSaved } from "@/hooks/useChatComposer";

export function ChatAutosaveIndicator({ chatId }: { chatId: string }) {
  const saved = useChatComposerSaved(chatId);
  return saved ? <span className="whitespace-nowrap">Автосохранение</span> : null;
}
