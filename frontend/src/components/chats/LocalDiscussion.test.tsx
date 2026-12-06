import { screen, within } from "@testing-library/react";
import { expect } from "vitest";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";
import { LocalDiscussion } from "./LocalDiscussion";

test("промпт и ответ сворачиваются, полный вывод открывается сбоку", async () => {
  const answer = Array.from({length: 80}, (_, i) => `Строка ответа ${i}`).join("\n");
  const { user } = renderWithProviders(<LocalDiscussion message={{id:"m1",author:"Я",local_prompt:"Объясни подход",content:answer,local_status:"idle",rendered_prompt:"Полный запрос и контекст"}} />);
  expect(screen.getByText("Только в Tracker")).toBeVisible();
  const expand = screen.getByRole("button", { name: "Показать полностью →" });
  await user.click(expand);
  expect(screen.getByRole("button", { name: "Свернуть" })).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Полный вывод" }));
  const dialog = screen.getByRole("dialog");
  expect(within(dialog).getByText("Полный запрос и контекст")).not.toBeVisible();
  await user.click(within(dialog).getByText("Полный запрос к модели"));
  expect(within(dialog).getByText("Полный запрос и контекст")).toBeVisible();
  expect(within(dialog).getByText(/Строка ответа 79/)).toBeVisible();
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("ожидание и ошибка остаются в локальном блоке", async () => {
  const { rerender } = renderWithProviders(<LocalDiscussion message={{id:"m",author:"Я",local_prompt:"Вопрос",content:"",local_status:"running"}} />);
  expect(screen.getByRole("status")).toHaveTextContent("думает");
  rerender(<LocalDiscussion message={{id:"m",author:"Я",local_prompt:"Вопрос",content:"",local_status:"failed",local_error:"Не удалось выполнить"}} />);
  expect(screen.getByText("Не удалось выполнить")).toBeVisible();
});
