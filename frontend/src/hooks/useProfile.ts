import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";
import type {
  CiAgentSettings,
  CiAgentProviderOption,
  JiraConnectionUpdate,
  JiraIssueDraft,
  JiraServer,
  LlmCompactUpdate,
  LlmThresholdsUpdate,
  SftpConnection,
  SshKeyUpdateRequest,
  User,
} from "@/lib/types";

const PROFILE_KEY = ["profile"] as const;

/** Раздел 15.1: собственные данные пользователя, в том числе SSH-ключ SFTP-шлюза. */
export function useProfile() {
  return useQuery({ queryKey: PROFILE_KEY, queryFn: () => api.get<User>("/profile") });
}

export function useUpdateSshKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: SshKeyUpdateRequest) => api.put<User>("/profile/ssh-key", body),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

/** Раздел 19.7: порог 5-часового окна лимита в профиле. */
export function useUpdateLlmThresholds() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: LlmThresholdsUpdate) => api.put<User>("/profile/llm-thresholds", body),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

export function useUpdateChatStartAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accountId: string | null) => api.put<User>("/profile/chat-start-account", { account_id: accountId }),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

/** Раздел 19.7: сжатие контекста `/compact` при смене LLM-аккаунта. */
export function useUpdateLlmCompact() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: LlmCompactUpdate) => api.put<User>("/profile/llm-compact", body),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

export function useDeleteSshKey() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.delete<User>("/profile/ssh-key"),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

/** Раздел 15.1: хост, порт, логин и отпечаток сервера для подключения по SFTP. */
export function useSftpConnection() {
  return useQuery({
    queryKey: ["profile", "sftp"] as const,
    queryFn: () => api.get<SftpConnection>("/profile/sftp"),
  });
}

export const JIRA_SERVER_KEY = ["jira", "server"] as const;

/** Раздел 15.6: адрес Jira из «Системных настроек» — сервер выбирает администратор. */
export function useJiraServer() {
  return useQuery({
    queryKey: JIRA_SERVER_KEY,
    queryFn: () => api.get<JiraServer>("/jira/server"),
  });
}

/** Раздел 15.6: личный доступ к Jira (email и токен) для импорта задач. */
export function useUpdateJiraConnection() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: JiraConnectionUpdate) => api.put<User>("/profile/jira", body),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

export function useDeleteJiraConnection() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () => api.delete<User>("/profile/jira"),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

/** Раздел 15.6: черновик формы новой задачи по ключу Jira — по нажатию кнопки. */
export function useJiraIssueDraft() {
  return useMutation({
    mutationFn: (key: string) =>
      api.get<JiraIssueDraft>(`/jira/issues/${encodeURIComponent(key.trim())}`),
  });
}

export function useUpdateCiAgentModel() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: CiAgentSettings) => api.put<User>("/profile/ci-agent-model", body),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}

export function useCiAgentOptions() {
  return useQuery({
    queryKey: ["profile", "ci-agent-options"],
    queryFn: () => api.get<CiAgentProviderOption[]>("/profile/ci-agent-options"),
  });
}


export function useUpdateChatAutoHide() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (days: number) => api.put<User>("/profile/chat-auto-hide", { days }),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}


export function useUpdateGitIdentity() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Pick<User, "git_user_name" | "git_user_email">) =>
      api.put<User>("/profile/git-identity", body),
    onSuccess: (profile) => queryClient.setQueryData(PROFILE_KEY, profile),
  });
}
