import { useEffect, useMemo, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useAuth } from "./useAuth";
import { chatComposer } from "@/lib/chatComposer";

function useComposerStore(chatId: string) {
  const client = useQueryClient();
  const { user } = useAuth();
  return useMemo(() => chatComposer(client, user?.id ?? "", chatId), [client, user?.id, chatId]);
}

/** Подписка строки списка без запуска сохранения и загрузки редактора. */
export function useChatComposerSaved(chatId: string) {
  const store = useComposerStore(chatId);
  const state = useSyncExternalStore(store.subscribe, store.snapshot);
  return state.saved && !state.saving && !state.error && !state.dirtyDraft && !state.dirtyPrompt
    && Boolean(state.draft.trim() || state.prompt.trim());
}

export function useChatComposer(chatId: string, server?: { draft: string; reply_prompt?: string }) {
  const store = useComposerStore(chatId);
  const state = useSyncExternalStore(store.subscribe, store.snapshot);
  useEffect(() => {
    if (server) store.sync(server);
  }, [store, server?.draft, server?.reply_prompt, server]);
  useEffect(() => {
    const flush = () => { void store.flush().catch(() => {}); };
    window.addEventListener("online", flush);
    return () => { window.removeEventListener("online", flush); flush(); };
  }, [store]);
  return { ...state, setDraft: store.setDraft, setPrompt: store.setPrompt,
    acceptGeneratedDraft: store.acceptGeneratedDraft, acceptDraft: store.acceptDraft, clearPrompt: store.clearPrompt, runAction: store.runAction,
    resolveConflict: store.resolveConflict, flush: store.flush };
}
