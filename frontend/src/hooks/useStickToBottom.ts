import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

/** Расстояние до конца ленты, в пределах которого она следует за новым содержимым. */
export const NEAR_BOTTOM_PX = 120;
/** Дальше этого расстояния от конца появляется кнопка «вниз». */
export const JUMP_BUTTON_PX = 200;

function distanceToBottom(feed: HTMLElement): number {
  return feed.scrollHeight - feed.scrollTop - feed.clientHeight;
}

/**
 * Лента, которая прокручивается вместе с новым содержимым (растущий ответ, новые
 * реплики), пока пользователь у её конца. Пролистал выше — лента стоит на месте, а
 * ``hasUnseen`` подсказывает, что ниже появилось новое, ``awayFromBottom`` — что лента
 * пролистана вверх настолько, что нужна кнопка «вниз»; ``scrollToBottom`` возвращает
 * к концу. ``contentSignal`` меняется, когда содержимое выросло.
 * ``contentRef`` привязывается к внутреннему блоку для учёта загрузки картинок.
 */
export function useStickToBottom<T extends HTMLElement>(
  contentSignal: unknown,
  prependKey?: unknown,
) {
  const ref = useRef<T>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  // Начало работы с лентой — у конца: история открывается снизу.
  const stuck = useRef(true);
  const previousPrependKey = useRef(prependKey);
  const previousContent = useRef(contentSignal);
  const layout = useRef<{ height: number; viewport: number } | null>(null);
  const [following, setFollowing] = useState(true);
  const [hasUnseen, setHasUnseen] = useState(false);
  const [awayFromBottom, setAwayFromBottom] = useState(false);

  const onScroll = useCallback(() => {
    const feed = ref.current;
    if (feed === null) return;
    const changedLayout = layout.current !== null && (
      layout.current.height !== feed.scrollHeight || layout.current.viewport !== feed.clientHeight
    );
    layout.current = { height: feed.scrollHeight, viewport: feed.clientHeight };
    if (stuck.current && changedLayout) {
      feed.scrollTo({ top: feed.scrollHeight });
      return;
    }
    const distance = distanceToBottom(feed);
    stuck.current = distance <= NEAR_BOTTOM_PX;
    setFollowing(stuck.current);
    setAwayFromBottom(distance > JUMP_BUTTON_PX);
    if (stuck.current) setHasUnseen(false);
  }, []);

  const scrollToBottom = useCallback(() => {
    const feed = ref.current;
    if (feed === null) return;
    stuck.current = true;
    setFollowing(true);
    layout.current = { height: feed.scrollHeight, viewport: feed.clientHeight };
    setHasUnseen(false);
    setAwayFromBottom(false);
    feed.scrollTo({ top: feed.scrollHeight });
  }, []);

  const refreshPosition = useCallback(() => {
    if (stuck.current) scrollToBottom();
    else onScroll();
  }, [onScroll, scrollToBottom]);

  const onContentChange = useCallback(() => {
    const feed = ref.current;
    if (feed === null) return;
    const sameContent = previousContent.current === contentSignal;
    previousContent.current = contentSignal;
    const prepended = previousPrependKey.current !== undefined
      && previousPrependKey.current !== prependKey;
    previousPrependKey.current = prependKey;
    if (prepended && !stuck.current && layout.current) {
      feed.scrollTop += feed.scrollHeight - layout.current.height;
      layout.current = { height: feed.scrollHeight, viewport: feed.clientHeight };
      setAwayFromBottom(distanceToBottom(feed) > JUMP_BUTTON_PX);
      return;
    }
    // ResizeObserver повторно сообщает уже учтённую подгрузку: это не новая реплика.
    if (sameContent && layout.current?.height === feed.scrollHeight) return;
    layout.current = { height: feed.scrollHeight, viewport: feed.clientHeight };
    // Без плавной прокрутки: она шлёт события прокрутки на полпути и «открепила» бы ленту.
    if (stuck.current) {
      feed.scrollTo({ top: feed.scrollHeight });
      setAwayFromBottom(false);
    } else {
      // Не у конца: новое содержимое ниже видимой части, о нём напоминает кнопка.
      setHasUnseen(true);
      setAwayFromBottom(distanceToBottom(feed) > JUMP_BUTTON_PX);
    }
  }, [prependKey, contentSignal]);

  useLayoutEffect(onContentChange, [contentSignal, onContentChange]);

  useEffect(() => {
    const content = contentRef.current;
    if (!content || typeof ResizeObserver === "undefined") return;
    // Картинки и раскрытые блоки меняют высоту уже после получения сообщений.
    const observer = new ResizeObserver(onContentChange);
    observer.observe(content);
    return () => observer.disconnect();
  }, [onContentChange]);

  useEffect(() => {
    const feed = ref.current;
    if (!feed || typeof ResizeObserver === "undefined") return;
    // Раскрытие редактора/клавиатура меняют viewport, но не высоту длинной истории.
    const observer = new ResizeObserver(refreshPosition);
    observer.observe(feed);
    return () => observer.disconnect();
  }, [refreshPosition]);

  return { ref, contentRef, onScroll, following, hasUnseen, awayFromBottom, scrollToBottom, refreshPosition };
}
