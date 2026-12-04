import { useState } from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test } from "vitest";
import { MentionTextarea } from "./MentionTextarea";
import { mentionEditor } from "@/lib/mentionEditor";
const users = [{user_id:"U1",name:"Иван Петров"},{user_id:"U2",name:"Иван Петров"}];
function Editor() {
  const [value,setValue] = useState("Привет ");
  return <><MentionTextarea aria-label="Ответ" value={value} onValueChange={setValue} users={users} /><output>{value}</output></>;
}
test("выбор @Имя сохраняет конкретный Slack ID, дальнейший ввод его не портит", async () => {
  const user = userEvent.setup();
  const {container} = render(<Editor />);
  const field = screen.getByRole("textbox",{name:"Ответ"});
  await user.click(field); await user.keyboard("{End}@Иван");
  await user.click(screen.getByRole("option",{name:"Иван Петров U2"}));
  expect(field).toHaveValue("Привет @Иван Петров ");
  expect(container.querySelector("output")).toHaveTextContent("Привет <@U2>");
  await user.keyboard("проверь релиз");
  expect(container.querySelector("output")).toHaveTextContent("Привет <@U2> проверь релиз");
});
test("клавиатура выбирает пользователя, Escape закрывает подсказки", async () => {
  const user = userEvent.setup(); render(<Editor />);
  await user.click(screen.getByRole("textbox")); await user.keyboard("{End}@Иван{ArrowDown}{Enter}");
  expect(screen.getByRole("textbox")).toHaveValue("Привет @Иван Петров ");
  await user.keyboard("@{Escape}");
  expect(screen.queryByRole("listbox")).toBeNull();
});
test("восстановление и редактирование не подменяют одинаковые имена", () => {
  const raw="😀 <@U2> и <@U1>";
  const editor=mentionEditor(raw,users);
  expect(editor.text).toBe("😀 @Иван Петров и @Иван Петров");
  expect(editor.edit(editor.text+"!")).toBe(raw+"!");
  expect(editor.edit(editor.text.replace("@Иван", "@Ива"))).toBe("😀 @Ива Петров и <@U1>");
});
