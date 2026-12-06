import { Fragment, type ReactNode } from "react";
import { Copy, Download } from "lucide-react";
import { Sheet, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { Button } from "@/components/ui/button";
import { copyText, downloadText } from "@/lib/textExport";
import { cn } from "@/lib/utils";
import { ScriptOutputText } from "@/components/tasks/ScriptOutputText";
import { AgentMessageText } from "@/components/tasks/AgentMessageText";

export interface OutputSection { title: string; text: string; view: "plain" | "agent" | "script"; collapsed?: boolean }

export function ConversationOutputSheet({ sections, title, filename, metadata, children, childrenAfterSections = 0, open, onOpenChange }: {
  sections: OutputSection[]; title: string; filename: string; metadata?: ReactNode; children?: ReactNode; childrenAfterSections?: number;
  open: boolean; onOpenChange: (open: boolean) => void;
}) {
  const fullText = sections.map((section) => `## ${section.title}\n\n${section.text}`).join("\n\n");

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent className="md:[&>[data-sheet-handle]]:hidden md:inset-y-0 md:left-auto md:right-0 md:top-0 md:h-dvh md:max-h-none md:w-[560px] md:rounded-none md:border-l md:border-t-0">
        <SheetTitle className="pr-10 text-subtitle font-extrabold">{title}</SheetTitle>
        {metadata}
        <div className="mt-3 flex gap-2">
          <Button size="sm" variant="secondary" disabled={!fullText} onClick={() => copyText(fullText)}>
            <Copy className="size-3.5" /> Копировать
          </Button>
          <Button
            size="sm"
            variant="secondary"
            disabled={!fullText}
            onClick={() => downloadText(fullText, filename)}
          >
            <Download className="size-3.5" /> Скачать
          </Button>
        </div>
        <div className="mt-4 flex flex-col gap-4">
          {childrenAfterSections === 0 && children}
          {sections.length === 0 && !children && <div className="text-note text-text-3">Вывода нет</div>}
          {sections.map((section, index) => {
            const Container = section.collapsed === undefined ? "section" : "details";
            const Heading = section.collapsed === undefined ? "div" : "summary";
            return (
            <Fragment key={section.title}>
            <Container {...(section.collapsed === undefined ? {} : { open: !section.collapsed })}>
              <Heading className={cn("mb-1 text-caption font-extrabold uppercase tracking-wider text-text-3", section.collapsed !== undefined && "cursor-pointer")}>
                {section.title}
              </Heading>
              <div
                className={cn(
                  "whitespace-pre-wrap rounded-lg p-3 leading-relaxed [overflow-wrap:anywhere]",
                  section.view === "agent" ? "bg-surface-2 text-body" : "font-mono text-small",
                  section.view === "script" && "border border-term-border bg-term-bg text-term-fg",
                  section.view === "plain" && "bg-surface-2",
                )}
              >
                {section.view === "script" && <ScriptOutputText text={section.text} />}
                {section.view === "agent" && <AgentMessageText text={section.text} />}
                {section.view === "plain" && section.text}
              </div>
            </Container>
            {index + 1 === childrenAfterSections && children}
            </Fragment>
          ); })}
        </div>
      </SheetContent>
    </Sheet>
  );
}
