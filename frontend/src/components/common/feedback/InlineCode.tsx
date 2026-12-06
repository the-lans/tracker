export function InlineCode({ text }: { text: string }) {
  return <code className="rounded border border-border bg-surface-2 px-1 py-0.5 font-mono text-danger-text">{text}</code>;
}
