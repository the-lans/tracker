import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, test, vi } from "vitest";
import { MentionTextarea } from "./MentionTextarea";
import { mentionEditor } from "@/lib/mentionEditor";
const users = [{user_id:"U1",name:"Иван Петров"},{user_id:"U2",name:"Иван Петров"}];
function Editor({ onSubmit, initial = "Привет " }: { onSubmit?: () => void; initial?: string } = {}) {
  const [value,setValue] = useState(initial);
  return <><MentionTextarea aria-label="Ответ" value={value} onValueChange={setValue} users={users} onSubmit={onSubmit} /><output>{value}</output></>;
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

test("редактирование длинного черновика сохраняет позицию и Slack ID", async () => {
  const initial = "<@U1>\n" + "Длинная строка текста.\n".repeat(150) + "КОНЕЦ";
  function LongEditor() {
    const [value, setValue] = useState(initial);
    return <><MentionTextarea aria-label="Длинный черновик" value={value} onValueChange={setValue} users={users} /><output>{value}</output></>;
  }
  const user = userEvent.setup();
  const { container } = render(<LongEditor />);
  const field = screen.getByRole("textbox", { name: "Длинный черновик" }) as HTMLTextAreaElement;
  field.focus();
  field.setSelectionRange(field.value.length, field.value.length);
  await user.keyboard("{Backspace}{Backspace}!");
  expect(field.value.endsWith("КОН!")).toBe(true);
  expect(field.selectionStart).toBe(field.value.length);
  const position = field.value.indexOf("строка") + 3;
  field.setSelectionRange(position, position + 2);
  await user.keyboard("Ж");
  expect(field.selectionStart).toBe(position + 1);
  expect(field.value.slice(position - 3, position + 1)).toBe("стрЖ");
  expect(container.querySelector("output")?.textContent?.startsWith("<@U1>\n")).toBe(true);
});


test("Enter выбирает упоминание без отправки, затем отправляет один раз", async () => {
  const submit = vi.fn(); const user = userEvent.setup(); render(<Editor onSubmit={submit} />);
  const field = screen.getByRole("textbox");
  await user.click(field); await user.keyboard("{End}@Иван{Enter}");
  expect(field).toHaveValue("Привет @Иван Петров "); expect(submit).not.toHaveBeenCalled();
  fireEvent.keyDown(field, { key: "Enter", isComposing: true });
  fireEvent.keyDown(field, { key: "Enter", repeat: true });
  expect(submit).not.toHaveBeenCalled();
  await user.keyboard("{Enter}"); expect(submit).toHaveBeenCalledTimes(1);
  await user.keyboard("@Иван"); await screen.findByRole("listbox");
  await user.keyboard("{Control>}{Enter}{/Control}");
  expect(field).toHaveValue("Привет @Иван Петров @Иван\n");
  expect(submit).toHaveBeenCalledTimes(1);
});

test("Ctrl+Enter заменяет выделение строкой и сохраняет Slack ID", async () => {
  const submit = vi.fn(); const user = userEvent.setup();
  const { container } = render(<Editor onSubmit={submit} initial="<@U2> XY" />);
  const field = screen.getByRole("textbox") as HTMLTextAreaElement;
  await user.click(field); field.setSelectionRange(field.value.length - 2, field.value.length);
  await user.keyboard("{Control>}{Enter}{/Control}");
  expect(field).toHaveValue("@Иван Петров \n");
  expect(field.selectionStart).toBe(field.value.length);
  expect(container.querySelector("output")?.textContent).toBe("<@U2> \n");
  expect(submit).not.toHaveBeenCalled();
});
