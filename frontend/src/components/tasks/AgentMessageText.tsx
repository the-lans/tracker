import { CodeBlock } from "@/components/common/feedback/CodeBlock";
import { parseMarkdown } from "@/lib/agentMarkdown";
import { cn } from "@/lib/utils";
import { AgentInline } from "@/components/common/feedback/AgentInline";
import { AgentMarkdownTable } from "@/components/tasks/AgentMarkdownTable";

/** Ответ агента в ленте: markdown-оформление, таблицы и подсветка блоков кода. */
export function AgentMessageText({ text }: { text: string }) {
  const blocks = parseMarkdown(text);
  return (
    <div className="flex min-w-0 max-w-full flex-col gap-2 whitespace-normal">
      {blocks.map((block, index) => {
        switch (block.kind) {
          case "heading":
            return (
              <div
                key={index}
                className={cn("font-extrabold text-text", block.level <= 2 ? "text-subtitle" : "text-lead")}
              >
                <AgentInline parts={block.parts} />
              </div>
            );
          case "list": {
            const ListTag = block.ordered ? "ol" : "ul";
            return (
              <ListTag
                key={index}
                {...(block.ordered ? { start: block.start } : {})}
                className={cn(
                  "flex flex-col gap-1 pl-5 marker:text-accent",
                  block.ordered ? "list-decimal marker:font-bold" : "list-disc",
                )}
              >
                {block.items.map((item, itemIndex) => (
                  <li key={itemIndex}>
                    <AgentInline parts={item} />
                  </li>
                ))}
              </ListTag>
            );
          }
          case "code":
            return (
              <CodeBlock key={index} code={block.code} language={block.language} />
            );
          case "table":
            return <AgentMarkdownTable key={index} align={block.align} header={block.header} rows={block.rows} />;
          default:
            return (
              <p key={index} className="whitespace-pre-wrap">
                <AgentInline parts={block.parts} />
              </p>
            );
        }
      })}
    </div>
  );
}
