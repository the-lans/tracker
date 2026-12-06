import { expect, test } from "vitest";
import { continuesMessageGroup } from "./messageGrouping";
const message = (created_at: string, author = "U1", local_prompt?: string) => ({ created_at, author, local_prompt });
test("группирует по ID автора с интервалом до минуты включительно", () => {
  const previous = message("2026-12-05T10:00:00Z");
  expect(continuesMessageGroup(message("2026-12-05T10:01:00Z"), previous)).toBe(true);
  expect(continuesMessageGroup(message("2026-12-05T10:01:01Z"), previous)).toBe(false);
  expect(continuesMessageGroup(message("2026-12-05T10:00:30Z", "U2"), previous)).toBe(false);
});
test("не пересекает дату, разделитель, локальное обсуждение и неправильный порядок", () => {
  const previous = message(new Date(2026, 11, 5, 23, 59, 50).toISOString());
  const nextDay = message(new Date(2026, 11, 6, 0, 0, 0).toISOString());
  expect(continuesMessageGroup(nextDay, previous)).toBe(false);
  expect(continuesMessageGroup(previous, previous, true)).toBe(false);
  expect(continuesMessageGroup({ ...previous, local_prompt: "вопрос" }, previous)).toBe(false);
  expect(continuesMessageGroup(previous, nextDay)).toBe(false);
  expect(continuesMessageGroup(message("invalid"), previous)).toBe(false);
});
