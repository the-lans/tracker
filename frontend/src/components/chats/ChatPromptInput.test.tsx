import { useRef, useState } from "react";
import { screen } from "@testing-library/react";
import { expect } from "vitest";
import { ChatPromptInput, type ChatPromptControls } from "./ChatPromptInput";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

function Editor() {
  const [value, setValue] = useState("");
  const [variables, setVariables] = useState(false);
  const controls = useRef<ChatPromptControls>(null);
  return <>
    <ChatPromptInput ref={controls} chatId="c1" aria-label="Промт" value={value} onValueChange={setValue}
      variablesOpen={variables} onVariablesOpenChange={setVariables} />
    <button onClick={() => controls.current?.preview()}>Предпросмотр</button>
    <button onClick={() => setVariables(!variables)}>Переменные</button>
  </>;
}

test("команда выбирается с клавиатуры и принимает произвольные аргументы", async ({ api }) => {
  api.respond("GET /chats/c1/commands", [{ id: "n1", name: "Ревью", slash_name: "review", argument_hint: "текст", description: "Проверить", node_type: "plain_prompt", revision: 1 }]);
  api.respond("POST /chats/c1/prompt/preview", {rendered_text:"Разбор двух слов"});
  const { user } = renderWithProviders(<Editor />);
  const field = screen.getByRole("textbox");
  await user.type(field, "/rev");
  await screen.findByRole("option");
  await user.keyboard("{Enter}");
  expect(field).toHaveValue("/review ");
  await user.keyboard('"два слова" другой текст');
  await user.click(screen.getByRole("button", {name:"Предпросмотр"}));
  expect(await screen.findByLabelText("После подстановки")).toHaveTextContent("Разбор двух слов");
  expect(api.mutations()).toEqual([{ method:"POST",path:"/chats/c1/prompt/preview",body:{text:'/review "два слова" другой текст'} }]);
  await user.type(field, "!");
  expect(screen.queryByLabelText("После подстановки")).toBeNull();
});

test("переменные вставляются в выделение, без полей задачи", async ({ api }) => {
  api.respond("GET /chats/c1/prompt/variables", [{name:"chat.title",description:"Название чата"},{name:"env.DOMAIN",description:"Глобальная переменная"}]);
  const { user } = renderWithProviders(<Editor />);
  const field = screen.getByRole("textbox");
  await user.type(field, "Заменить");
  (field as HTMLTextAreaElement).setSelectionRange(0, 8);
  await user.click(screen.getByRole("button", {name:"Переменные"}));
  expect(screen.queryByRole("button", {name:"{{task.title}}"})).toBeNull();
  await user.click(await screen.findByRole("button", {name:"{{chat.title}}"}));
  expect(field).toHaveValue("{{chat.title}}");
  expect(field).toHaveFocus();
});
