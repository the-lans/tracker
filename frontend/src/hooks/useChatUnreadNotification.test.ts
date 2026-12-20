import { renderHook, fireEvent } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import { useChatUnreadNotification } from "./useChatUnreadNotification";

afterEach(() => document.querySelectorAll('link[rel="icon"]').forEach(icon => icon.remove()));

test("значок следует непрочитанным чатам и не очищается взаимодействием", () => {
  document.head.insertAdjacentHTML("beforeend", '<link rel="icon" type="image/svg+xml" href="/favicon.svg">');
  const { rerender, unmount } = renderHook(({ unread }) => useChatUnreadNotification(unread), { initialProps: { unread: false } });
  const icon = document.querySelector('link[rel="icon"]')!;
  expect(icon.getAttribute("href")).toBe("/favicon.svg");
  rerender({ unread: true });
  expect(icon.getAttribute("href")).toBe("/favicon-unread.png");
  fireEvent.pointerDown(document); fireEvent.keyDown(document, { key: "a" });
  expect(icon.getAttribute("href")).toBe("/favicon-unread.png");
  rerender({ unread: false });
  expect(icon.getAttribute("href")).toBe("/favicon.svg");
  expect(icon.getAttribute("type")).toBe("image/svg+xml");
  rerender({ unread: true }); unmount();
  expect(icon.getAttribute("href")).toBe("/favicon.svg");
});

test("созданный временный favicon удаляется при выходе", () => {
  const { unmount } = renderHook(() => useChatUnreadNotification(true));
  expect(document.querySelector('link[rel="icon"]')?.getAttribute("href")).toBe("/favicon-unread.png");
  unmount();
  expect(document.querySelector('link[rel="icon"]')).toBeNull();
});
