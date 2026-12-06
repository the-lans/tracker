import { useState } from "react";
import { Activity } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ConversationOutputSheet } from "@/components/common/dialogs/ConversationOutputSheet";
import { ChatActivity } from "./ChatActivity";

export function ChatActivityHistory({ chatId, generationId }: { chatId: string; generationId: string }) {
  const [open, setOpen] = useState(false);
  return <>
    <Button size="compact" variant="ghost" onClick={() => setOpen(true)}><Activity aria-hidden />Активность последнего ответа</Button>
    <ConversationOutputSheet open={open} onOpenChange={setOpen} title="Активность ответа модели" sections={[]}
      filename={`chat-activity-${generationId}.md`}>
      {open && <ChatActivity chatId={chatId} generationId={generationId} history />}
    </ConversationOutputSheet>
  </>;
}
