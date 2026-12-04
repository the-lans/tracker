import { createElement } from "react";
import { act, render, fireEvent, renderHook } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";
import { JUMP_BUTTON_PX, NEAR_BOTTOM_PX, useStickToBottom } from "@/hooks/useStickToBottom";

const SCROLL_HEIGHT = 2000;
const CLIENT_HEIGHT = 600;

/** Лента с заданным расстоянием до конца: jsdom сам размеров не считает. */
function setup() {
  const feed = document.createElement("div");
  const metrics = { scrollTop: SCROLL_HEIGHT - CLIENT_HEIGHT, height: SCROLL_HEIGHT };
  Object.defineProperties(feed, {
    scrollHeight: { get: () => metrics.height },
    clientHeight: { get: () => CLIENT_HEIGHT },
    scrollTop: { get: () => metrics.scrollTop },
  });
  const scrollTo = vi.fn();
  feed.scrollTo = scrollTo as unknown as typeof feed.scrollTo;

  const view = renderHook(
    ({ signal }) => useStickToBottom<HTMLDivElement>(signal),
    {
      initialProps: { signal: 0 },
    },
  );
  (view.result.current.ref as { current: HTMLDivElement | null }).current =
    feed;

  return {
    scrollTo,
    /** Пользователь остановился в `distance` px от конца ленты. */
    stopAt(distance: number) {
      metrics.scrollTop = metrics.height - CLIENT_HEIGHT - distance;
      view.result.current.onScroll();
    },
    grow(signal: number) {
      view.rerender({ signal });
    },
    resizeBeforeObserver(height: number) {
      metrics.height = height;
      act(() => view.result.current.onScroll());
    },
    get following() {
      return view.result.current.following;
    },
    get hasUnseen() {
      return view.result.current.hasUnseen;
    },
    get awayFromBottom() {
      return view.result.current.awayFromBottom;
    },
    scrollToBottom() {
      act(() => view.result.current.scrollToBottom());
    },
  };
}

describe("useStickToBottom", () => {
  test("лента открыта у конца — следует за новым содержимым", () => {
    const feed = setup();

    feed.grow(1);

    expect(feed.scrollTo).toHaveBeenCalledWith({ top: SCROLL_HEIGHT });
  });

  test("пользователь у конца (в пределах порога) — лента следует", () => {
    const feed = setup();
    feed.stopAt(NEAR_BOTTOM_PX);

    feed.grow(1);

    expect(feed.scrollTo).toHaveBeenCalledTimes(1);
  });

  test("пролистал выше порога — лента стоит на месте", () => {
    const feed = setup();
    feed.stopAt(NEAR_BOTTOM_PX + 1);

    feed.grow(1);
    feed.grow(2);

    expect(feed.scrollTo).not.toHaveBeenCalled();
  });

  test("вернулся к концу — лента снова следует", () => {
    const feed = setup();
    feed.stopAt(500);
    feed.grow(1);
    feed.stopAt(40);

    feed.grow(2);

    expect(feed.scrollTo).toHaveBeenCalledTimes(1);
  });

  test("содержимое не менялось — лента не прокручивается", () => {
    const feed = setup();

    feed.grow(0);

    expect(feed.scrollTo).not.toHaveBeenCalled();
  });

  describe("подсказка о новом", () => {
    test("у конца её нет", () => {
      const feed = setup();

      feed.grow(1);

      expect(feed.hasUnseen).toBe(false);
    });

    test("пролистал вверх, содержимое выросло — подсказка появляется", () => {
      const feed = setup();
      feed.stopAt(500);

      feed.grow(1);

      expect(feed.hasUnseen).toBe(true);
    });

    test("вернулся к концу вручную — подсказка уходит", () => {
      const feed = setup();
      feed.stopAt(500);
      feed.grow(1);

      act(() => feed.stopAt(20));

      expect(feed.hasUnseen).toBe(false);
    });

    test("кнопка прокручивает к концу, подсказка уходит, лента следует снова", () => {
      const feed = setup();
      feed.stopAt(500);
      feed.grow(1);

      feed.scrollToBottom();
      feed.grow(2);

      expect(feed.scrollTo).toHaveBeenCalledWith({ top: SCROLL_HEIGHT });
      expect(feed.scrollTo).toHaveBeenCalledTimes(2);
      expect(feed.hasUnseen).toBe(false);
    });
  });

  describe("кнопка «вниз»", () => {
    test("у конца и в пределах порога её нет", () => {
      const feed = setup();

      act(() => feed.stopAt(0));
      expect(feed.awayFromBottom).toBe(false);
      act(() => feed.stopAt(JUMP_BUTTON_PX));
      expect(feed.awayFromBottom).toBe(false);
    });

    test("пролистал заметно вверх — кнопка есть и без нового содержимого", () => {
      const feed = setup();

      act(() => feed.stopAt(JUMP_BUTTON_PX + 1));

      expect(feed.awayFromBottom).toBe(true);
      expect(feed.hasUnseen).toBe(false);
    });

    test("вернулся к концу вручную — кнопка уходит", () => {
      const feed = setup();
      act(() => feed.stopAt(800));

      act(() => feed.stopAt(30));

      expect(feed.awayFromBottom).toBe(false);
    });

    test("«вниз» прокручивает к концу и убирает кнопку", () => {
      const feed = setup();
      act(() => feed.stopAt(800));

      feed.scrollToBottom();

      expect(feed.scrollTo).toHaveBeenCalledWith({ top: SCROLL_HEIGHT });
      expect(feed.awayFromBottom).toBe(false);
    });

    test("содержимое выросло, пока лента пролистана вверх, — кнопка остаётся", () => {
      const feed = setup();
      act(() => feed.stopAt(800));

      feed.grow(1);

      expect(feed.awayFromBottom).toBe(true);
      expect(feed.hasUnseen).toBe(true);
    });
  });
});


test("увеличение высоты до ResizeObserver не отключает удержание конца", () => {
  const feed = setup();
  feed.grow(1);
  feed.resizeBeforeObserver(SCROLL_HEIGHT + 500);
  expect(feed.following).toBe(true);
  expect(feed.scrollTo).toHaveBeenLastCalledWith({ top: SCROLL_HEIGHT + 500 });
});


test.each([true, false])("изменение высоты viewport сохраняет режим следования: %s", (following) => {
  const callbacks = new Map<Element, ResizeObserverCallback>();
  vi.stubGlobal("ResizeObserver", class {
    constructor(private callback: ResizeObserverCallback) {}
    observe(element: Element) { callbacks.set(element, this.callback); }
    disconnect() {}
  });
  function Feed() {
    const state = useStickToBottom<HTMLDivElement>(0);
    return createElement("div", { ref: state.ref, onScroll: state.onScroll, "data-testid": "feed" },
      createElement("div", { ref: state.contentRef }));
  }
  const view = render(createElement(Feed));
  try {
    const feed = view.getByTestId("feed");
    const metrics = { height: 600, top: 1400 };
    Object.defineProperties(feed, {
      scrollHeight: { get: () => 2000 }, clientHeight: { get: () => metrics.height },
      scrollTop: { get: () => metrics.top },
    });
    const scrollTo = vi.fn();
    feed.scrollTo = scrollTo;
    act(() => callbacks.get(feed)!([], {} as ResizeObserver));
    metrics.top = following ? 1400 : 500;
    act(() => fireEvent.scroll(feed));
    scrollTo.mockClear();
    metrics.height = 300;
    act(() => callbacks.get(feed)!([], {} as ResizeObserver));
    if (following) expect(scrollTo).toHaveBeenLastCalledWith({ top: 2000 });
    else expect(scrollTo).not.toHaveBeenCalled();
  } finally {
    view.unmount();
    vi.unstubAllGlobals();
  }
});
