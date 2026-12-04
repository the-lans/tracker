import shortcodes from "@/data/slack-emoji/shortcodes.json";

const EMOJI: Readonly<Record<string, string>> = shortcodes;

/** Полный локальный набор shortcodes с алиасами и последовательностями оттенков кожи. */
export function slackReactionLabel(name: string): string {
  return EMOJI[name] ?? `:${name}:`;
}
