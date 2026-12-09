import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/apiClient";

interface TimelineMessage { id: string; received_at?: string; created_at?: string; local_status?: string | null }
interface MessagePage<T> {
  items: T[];
  older_cursor: string | null;
  has_more: boolean;
  refreshed?: T[];
  removed_ids?: string[];
  history_days?: number | null;
  history_cutoff?: string | null;
  expired_unread_at?: string | null;
}
interface Timeline<T> extends MessagePage<T> { catchingUp: boolean; refreshOffset: number; resetHistory: boolean }
const PAGE_SIZE = 50;
const ACTIVE_DISCUSSION = new Set(["queued", "running", "awaiting_limit", "stopping", "injecting"]);

function cursor(message: TimelineMessage): string | undefined {
  return message.received_at ? `${message.received_at}|${message.id}` : undefined;
}

/** Кеш учитывает и явные удаления, и текущую границу доступной истории. */
function mergeMessages<T extends TimelineMessage>(previous: T[], page: MessagePage<T>): T[] {
  const messages = new Map(previous.map((message) => [message.id, message]));
  for (const message of [...page.items, ...(page.refreshed ?? [])]) messages.set(message.id, message);
  for (const id of page.removed_ids ?? []) messages.delete(id);
  const cutoff = Date.parse(page.history_cutoff ?? "");
  return [...messages.values()].filter((message) => {
    const at = Date.parse(message.created_at ?? message.received_at ?? "");
    return !Number.isFinite(cutoff) || !Number.isFinite(at) || at >= cutoff;
  }).sort((a, b) => {
    const at = a.received_at ?? a.created_at;
    const bt = b.received_at ?? b.created_at;
    if (!at || !bt) return 0;
    return at.localeCompare(bt) || a.id.localeCompare(b.id);
  });
}

/** Старый ответ не может вернуть сообщения, уже вышедшие за N дней. */
function currentCutoff<T>(current: Timeline<T> | undefined, page: MessagePage<T>): string | null {
  const previous = current?.history_cutoff;
  const incoming = page.history_cutoff;
  return previous && (!incoming || Date.parse(previous) > Date.parse(incoming))
    ? previous : incoming ?? null;
}

/** Активный ответ сверяем каждый раз, остальную загруженную историю — по кругу. */
function refreshBatch<T extends TimelineMessage>(current: Timeline<T> | undefined) {
  const items = current?.items ?? [];
  const active = items.filter((message) => ACTIVE_DISCUSSION.has(message.local_status ?? ""))
    .slice(0, PAGE_SIZE - 1).map((message) => message.id);
  const ids = new Set(active);
  const offset = items.length ? (current?.refreshOffset ?? 0) % items.length : 0;
  let visited = 0;
  while (visited < items.length && ids.size < PAGE_SIZE) {
    ids.add(items[(offset + visited) % items.length].id);
    visited++;
  }
  return { ids: [...ids], nextOffset: items.length ? (offset + visited) % items.length : 0 };
}

/** Порционная история с ограниченной сверкой кеша; открытие не ждёт обхода старых страниц. */
export function useChatMessages<T extends TimelineMessage>(chatId: string, active: boolean) {
  const client = useQueryClient();
  const olderRequest = useRef(false);
  const key = ["chat", chatId, "messages"];
  const endpoint = `/chats/${chatId}/messages/page`;
  const query = useQuery({
    queryKey: key,
    queryFn: async (): Promise<Timeline<T>> => {
      const previous = client.getQueryData<Timeline<T>>(key);
      const anchor = previous?.items.at(-Math.min(previous.items.length, PAGE_SIZE));
      const restarting = Boolean(previous?.resetHistory || !previous?.items.length);
      const after = !restarting && anchor ? cursor(anchor) : undefined;
      const batch = restarting ? { ids: [], nextOffset: 0 } : refreshBatch(previous);
      const params = new URLSearchParams({ limit: after ? "100" : String(PAGE_SIZE) });
      if (after) params.set("after", after);
      for (const id of batch.ids) params.append("refresh_id", id);
      const page = await api.get<MessagePage<T>>(`${endpoint}?${params}`);
      const changedPolicy = previous && (previous.history_days ?? null) !== (page.history_days ?? null);
      const reset = !restarting && Boolean(changedPolicy || (previous?.items.length && !mergeMessages(previous.items, {
        ...page, items: [], refreshed: [],
      }).length));
      // За время запроса пользователь мог подгрузить предыдущую страницу.
      const current = restarting ? undefined : client.getQueryData<Timeline<T>>(key);
      const history_cutoff = changedPolicy ? page.history_cutoff ?? null : currentCutoff(current, page);
      return {
        ...page,
        history_days: page.history_days ?? null,
        history_cutoff,
        items: mergeMessages(current?.items ?? [], { ...page, history_cutoff }),
        older_cursor: reset ? null : current ? current.older_cursor : page.older_cursor,
        catchingUp: Boolean(after && page.has_more && !reset),
        refreshOffset: reset ? 0 : batch.nextOffset,
        // Сразу скрываем недоступный текст; новый начальный курсор получаем отдельно.
        resetHistory: reset,
      };
    },
    refetchInterval: active ? 2000 : 10000,
  });
  const { dataUpdatedAt, isFetching, isError, refetch } = query;
  const catchingUp = query.data?.catchingUp;
  const resetHistory = query.data?.resetHistory;
  const latestId = query.data?.items.at(-1)?.id;
  useEffect(() => {
    if ((catchingUp || resetHistory) && !isFetching && !isError) void refetch();
  }, [dataUpdatedAt, latestId, catchingUp, resetHistory, isFetching, isError, refetch]);
  const older = useMutation({
    mutationFn: async () => {
      try {
        const before = client.getQueryData<Timeline<T>>(key)?.older_cursor;
        if (!before) return;
        const params = new URLSearchParams({ limit: String(PAGE_SIZE), before });
        const page = await api.get<MessagePage<T>>(`${endpoint}?${params}`);
        const current = client.getQueryData<Timeline<T>>(key);
        if (!current) return;
        if (current.resetHistory || (current.history_days ?? null) !== (page.history_days ?? null)) {
          void client.invalidateQueries({ queryKey: key });
          return;
        }
        const history_cutoff = currentCutoff(current, page);
        client.setQueryData<Timeline<T>>(key, (latest) => latest && ({
          ...latest,
          history_cutoff,
          items: mergeMessages(latest.items, { ...page, history_cutoff }),
          older_cursor: page.older_cursor,
        }));
      } finally {
        olderRequest.current = false;
      }
    },
  });
  return { ...query, data: query.data?.items, catchingUp: query.data?.catchingUp ?? false, expiredUnreadAt: query.data?.expired_unread_at, hasOlder: Boolean(query.data?.older_cursor),
    loadOlder: () => {
      if (olderRequest.current) return;
      olderRequest.current = true;
      older.mutate();
    }, loadingOlder: older.isPending, olderError: older.isError };
}
