import { screen, waitFor } from "@testing-library/react";
import { expect } from "vitest";
import { TaskLogsPanel } from "@/components/tasks/TaskLogsPanel";
import { makeNodeLog } from "@/test/factories";
import { renderWithProviders } from "@/test/renderWithProviders";
import { test } from "@/test/fixtures";

test("логи показываются от новых к старым, исходный массив не меняется", async ({ api }) => {
  const logs = [
    makeNodeLog({ id: "old", attempt_number: 1 }),
    makeNodeLog({ id: "new", attempt_number: 2 }),
  ];
  api.respond("GET /tasks/t1/node-logs", logs);
  renderWithProviders(<TaskLogsPanel taskId="t1" header={null} />);
  await waitFor(() => expect(screen.getAllByRole("button", { name: /попытка/ })).toHaveLength(2));
  const rows = screen.getAllByRole("button").filter((row) => row.textContent?.includes("попытка"));
  expect(rows.map((row) => row.textContent)).toEqual([
    expect.stringContaining("попытка 2"), expect.stringContaining("попытка 1"),
  ]);
  expect(logs.map((log) => log.id)).toEqual(["old", "new"]);
});
