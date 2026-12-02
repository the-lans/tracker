import { useQuery } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import { useInvalidatingMutation } from "@/hooks/useInvalidatingMutation";

export interface AgentPrompt {
  key: string;
  title: string;
  description: string;
  kind: "system" | "message";
  text: string;
  default_text: string;
  variables: Record<string, string>;
  overridden: boolean;
  revision: number;
  updated_at: string | null;
}

const KEY = ["admin", "agent-prompts"] as const;

export function useAgentPrompts() {
  return useQuery({ queryKey: KEY, queryFn: () => api.get<AgentPrompt[]>("/agent-prompts") });
}

export function useSaveAgentPrompt() {
  return useInvalidatingMutation(
    ({ key, text, revision }: Pick<AgentPrompt, "key" | "text" | "revision">) =>
      api.put<AgentPrompt>(`/agent-prompts/${encodeURIComponent(key)}`, { text, revision }),
    [KEY],
  );
}

export function useResetAgentPrompt() {
  return useInvalidatingMutation(
    ({ key, revision }: Pick<AgentPrompt, "key" | "revision">) =>
      api.delete<AgentPrompt>(`/agent-prompts/${encodeURIComponent(key)}?revision=${revision}`),
    [KEY],
  );
}
