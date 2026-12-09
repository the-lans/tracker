import type { QueryClient } from "@tanstack/react-query";
import { api, ApiError } from "./apiClient";
import { sessionGeneration } from "@/stores/authContext";

interface Values { draft: string; prompt: string }
interface Saved { draft: string; reply_prompt?: string }
interface Pending { draft?: string; prompt?: string; expected_draft?: string; expected_prompt?: string }
interface Revisions { draft: number; prompt: number }
interface Snapshot extends Values {
  dirtyDraft: boolean; dirtyPrompt: boolean; saving: boolean;
  error: boolean; localCopy: boolean; saved: boolean; actionPending: boolean;
  conflict: Values | null;
}
const stores = new WeakMap<QueryClient, Map<string, ChatComposer>>();
const SAVE_DELAY = 600;

/** Один редактор на чат: очередь записи переживает размонтирование страницы. */
class ChatComposer {
  private listeners = new Set<() => void>();
  private timer: ReturnType<typeof setTimeout> | undefined;
  private flight: Promise<void> | undefined;
  private generation = sessionGeneration();
  private initialized = false;
  private baseDraft: string | undefined;
  private basePrompt: string | undefined;
  private revision = { draft: 0, prompt: 0 };
  private state: Snapshot;

  constructor(private client: QueryClient, private chatId: string, private storageKey: string) {
    const pending: Pending = {};
    try {
      const value: unknown = JSON.parse(localStorage.getItem(storageKey) ?? "{}");
      if (value && typeof value === "object") {
        if ("draft" in value && typeof value.draft === "string") pending.draft = value.draft;
        if ("prompt" in value && typeof value.prompt === "string") pending.prompt = value.prompt;
        if ("expected_draft" in value && typeof value.expected_draft === "string") this.baseDraft = value.expected_draft;
        if ("expected_prompt" in value && typeof value.expected_prompt === "string") this.basePrompt = value.expected_prompt;
      }
    } catch { /* Недоступное хранилище не мешает серверному сохранению. */ }
    this.state = {
      draft: pending.draft ?? "", prompt: pending.prompt ?? "",
      dirtyDraft: pending.draft !== undefined, dirtyPrompt: pending.prompt !== undefined,
      saving: false, error: false, localCopy: Object.keys(pending).length > 0, saved: false,
      actionPending: false, conflict: null,
    };
  }
  snapshot = () => this.state;
  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  };
  private publish(patch: Partial<Snapshot>) {
    this.state = { ...this.state, ...patch };
    this.listeners.forEach(listener => listener());
  }
  private persist() {
    const pending: Pending = {};
    if (this.state.dirtyDraft) { pending.draft = this.state.draft; pending.expected_draft = this.baseDraft; }
    if (this.state.dirtyPrompt) { pending.prompt = this.state.prompt; pending.expected_prompt = this.basePrompt; }
    try {
      if (Object.keys(pending).length) localStorage.setItem(this.storageKey, JSON.stringify(pending));
      else localStorage.removeItem(this.storageKey);
      this.publish({ localCopy: true });
    } catch { this.publish({ localCopy: false }); }
  }
  private schedule() {
    clearTimeout(this.timer);
    if (this.state.conflict || this.state.actionPending) return;
    this.timer = setTimeout(() => { void this.flush().catch(() => {}); }, SAVE_DELAY);
  }
  sync = (server: Saved) => {
    const prompt = server.reply_prompt ?? "";
    let conflict = this.state.conflict ? { draft: server.draft, prompt } : null;
    if (!this.initialized) {
      // Старые локальные копии без базового снимка нельзя автоматически записывать.
      if (this.state.dirtyDraft && server.draft !== this.state.draft && server.draft !== this.baseDraft
        || this.state.dirtyPrompt && prompt !== this.state.prompt && prompt !== this.basePrompt) {
        conflict = { draft: server.draft, prompt };
      }
      if (this.baseDraft === undefined && this.state.draft === server.draft) this.baseDraft = server.draft;
      if (this.basePrompt === undefined && this.state.prompt === prompt) this.basePrompt = prompt;
    }
    if (!this.state.dirtyDraft) {
      this.baseDraft = server.draft;
      if (this.state.draft !== server.draft) this.revision.draft++;
    }
    if (!this.state.dirtyPrompt) {
      this.basePrompt = prompt;
      if (this.state.prompt !== prompt) this.revision.prompt++;
    }
    this.publish({
      ...(!this.state.dirtyDraft && { draft: server.draft }),
      ...(!this.state.dirtyPrompt && { prompt }), conflict,
    });
    if (!this.initialized) {
      this.initialized = true;
      if (this.state.dirtyDraft || this.state.dirtyPrompt) this.schedule();
    }
  };
  setDraft = (draft: string) => {
    this.revision.draft++;
    this.publish({ draft, dirtyDraft: true, error: false, saved: false });
    this.persist(); this.schedule();
  };
  setPrompt = (prompt: string) => {
    this.revision.prompt++;
    this.publish({ prompt, dirtyPrompt: true, error: false, saved: false });
    this.persist(); this.schedule();
  };
  clearPrompt = (revision: number, sent: string) => {
    if (this.revision.prompt !== revision || this.state.prompt !== sent) return false;
    this.setPrompt(""); return true;
  };
  acceptDraft = (draft: string, revision: number) => {
    this.baseDraft = draft;
    if (this.revision.draft === revision) {
      this.revision.draft++;
      this.publish({ draft, dirtyDraft: false });
    }
    this.persist();
    if (this.state.dirtyDraft) this.schedule();
  };
  acceptGeneratedDraft = async (draft: string, serverDraft = draft) => {
    // Дожидаемся записи очистки: её запоздалый ответ не должен убрать новый результат.
    await this.flight?.catch(() => {});
    if (this.state.draft.trim() || !draft.trim()) return;
    const conflict = this.state.conflict && this.state.dirtyPrompt
      && this.state.prompt !== this.state.conflict.prompt ? this.state.conflict : null;
    this.baseDraft = serverDraft;
    this.revision.draft++;
    this.publish({ draft, dirtyDraft: draft !== serverDraft, conflict, error: Boolean(conflict) });
    this.persist();
    if (this.state.dirtyDraft) this.schedule();
  };
  runAction = async <T>(perform: (revision: Revisions) => Promise<T>): Promise<T> => {
    if (this.state.actionPending) throw new Error("Дождитесь завершения операции чата");
    this.publish({ actionPending: true });
    try { return await perform({ ...this.revision }); }
    finally {
      this.publish({ actionPending: false });
      if (this.state.dirtyDraft || this.state.dirtyPrompt) this.schedule();
    }
  };
  resolveConflict = (choice: "local" | "server") => this.runAction(async (revision) => {
    if (this.generation !== sessionGeneration()) throw new Error("Сессия изменена");
    const server = await api.get<Saved>(`/chats/${this.chatId}`);
    if (this.generation !== sessionGeneration()) return;
    await this.client.cancelQueries({ queryKey: ["chat", this.chatId], exact: true });
    this.client.setQueryData<Saved>(["chat", this.chatId], current => current ? { ...current, ...server } : current);
    this.baseDraft = server.draft; this.basePrompt = server.reply_prompt ?? "";
    if (choice === "server") {
      const replaceDraft = this.revision.draft === revision.draft;
      const replacePrompt = this.revision.prompt === revision.prompt;
      if (replaceDraft) this.revision.draft++;
      if (replacePrompt) this.revision.prompt++;
      this.publish({
        ...(replaceDraft && { draft: this.baseDraft, dirtyDraft: false }),
        ...(replacePrompt && { prompt: this.basePrompt, dirtyPrompt: false }),
        conflict: null, error: false, saved: false,
      });
      this.persist();
    } else {
      this.publish({ conflict: null, error: false }); this.persist(); await this.flush();
    }
  });
  flush = (): Promise<void> => {
    clearTimeout(this.timer);
    if (this.flight) return this.flight;
    if (!this.state.dirtyDraft && !this.state.dirtyPrompt) return Promise.resolve();
    if (this.state.conflict) return Promise.reject(new Error("Сравните варианты текста перед записью"));
    this.flight = this.save().finally(() => { this.flight = undefined; });
    return this.flight;
  };
  private async save() {
    this.publish({ saving: true, error: false });
    try {
      if (!this.initialized) throw new Error("Дождитесь загрузки чата");
      while (this.state.dirtyDraft || this.state.dirtyPrompt) {
        if (this.generation !== sessionGeneration()) throw new Error("Сессия изменена");
        const body: Pending = {};
        if (this.state.dirtyDraft) {
          if (this.baseDraft === undefined) throw new Error("Нет исходного снимка черновика");
          body.draft = this.state.draft; body.expected_draft = this.baseDraft;
        }
        if (this.state.dirtyPrompt) {
          if (this.basePrompt === undefined) throw new Error("Нет исходного снимка промпта");
          body.prompt = this.state.prompt; body.expected_prompt = this.basePrompt;
        }
        const updated = await api.put<Saved | undefined>(`/chats/${this.chatId}/draft`, body);
        if (this.generation !== sessionGeneration()) return;
        await this.client.cancelQueries({ queryKey: ["chat", this.chatId], exact: true });
        if (body.draft !== undefined) this.baseDraft = updated?.draft ?? body.draft;
        if (body.prompt !== undefined) this.basePrompt = updated?.reply_prompt ?? body.prompt;
        this.client.setQueryData<Saved>(["chat", this.chatId], current => current ? {
          ...current,
          ...(body.draft !== undefined && { draft: this.baseDraft! }),
          ...(body.prompt !== undefined && { reply_prompt: this.basePrompt! }),
        } : current);
        this.publish({
          dirtyDraft: this.state.dirtyDraft && !(body.draft !== undefined && this.state.draft === body.draft),
          dirtyPrompt: this.state.dirtyPrompt && !(body.prompt !== undefined && this.state.prompt === body.prompt),
        });
        this.persist();
      }
      this.publish({ saved: true });
    } catch (error) {
      if (error instanceof ApiError && error.code === "chat_composer_conflict") {
        try {
          const server = await api.get<Saved>(`/chats/${this.chatId}`);
          if (this.generation === sessionGeneration()) this.publish({ conflict: { draft: server.draft, prompt: server.reply_prompt ?? "" } });
        } catch { /* Локальная копия остаётся доступной, повтор перечитает сервер. */ }
      }
      this.publish({ error: true }); throw error;
    } finally { this.publish({ saving: false }); }
  }
}

export function chatComposer(client: QueryClient, userId: string, chatId: string) {
  let cache = stores.get(client);
  if (!cache) { cache = new Map(); stores.set(client, cache); }
  const key = `${sessionGeneration()}:${userId}:${chatId}`;
  let store = cache.get(key);
  if (!store) {
    store = new ChatComposer(client, chatId, `tracker.chat-composer:${userId}:${chatId}`);
    cache.set(key, store);
  }
  return store;
}
