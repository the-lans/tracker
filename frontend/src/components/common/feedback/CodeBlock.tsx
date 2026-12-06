import { highlightCode, type CodeTokenKind } from "@/lib/agentMarkdown";

// Та же палитра темы (--term-*), что у вывода скрипта (ScriptOutputText).
const CODE_TOKEN_CLASS: Record<CodeTokenKind, string> = {
  text: "",
  keyword: "text-term-keyword",
  string: "text-term-string",
  number: "text-term-number",
  comment: "italic text-term-comment",
};

export function CodeBlock({ code, language }: { code: string; language?: string }) {
  return (
    <pre
      className="max-w-full overflow-x-auto rounded-lg border border-term-border bg-term-bg p-3 font-mono text-small leading-relaxed text-term-fg"
    >
      {language && (
        <div className="mb-1 text-caption font-bold uppercase text-term-muted">{language}</div>
      )}
      <code>
        {highlightCode(code).map((token, tokenIndex) => (
          <span key={tokenIndex} className={CODE_TOKEN_CLASS[token.kind]}>
            {token.text}
          </span>
        ))}
      </code>
    </pre>
  );
}
