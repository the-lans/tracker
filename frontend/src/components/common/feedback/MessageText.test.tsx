import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { MessageText } from "./MessageText";

test("различает своё и чужое упоминания даже при одинаковых именах", () => {
  const { container } = render(<MessageText content="@Иван и @Иван" parts={[
    { text: "@Иван", user_id: "U1", is_self: true },
    { text: " и " },
    { text: "@Иван", user_id: "U2", is_self: false },
  ]} />);
  expect(screen.getByTitle("Упоминание вас")).toHaveClass("bg-warning-tint");
  expect(container.querySelector(".bg-info-tint")).toHaveTextContent("@Иван");
  expect(container).toHaveTextContent("@Иван и @Иван");
});

test("обычный текст и HTML отображаются как текст без подсветки", () => {
  const { container } = render(<MessageText content={'Привет @Иван <script>alert(1)</script>'} />);
  expect(container.querySelector("span, script")).toBeNull();
  expect(container).toHaveTextContent("Привет @Иван <script>alert(1)</script>");
});

test("делает обычные и Slack-ссылки кликабельными, сохраняя адрес", () => {
  render(<MessageText content={'Сайт https://example.com/a. <https://example.com/item?a=1&amp;b=2|Задача>'} />);
  expect(screen.getByRole("link", { name: "https://example.com/a" })).toHaveAttribute("href", "https://example.com/a");
  const link = screen.getByRole("link", { name: "Задача" });
  expect(link).toHaveAttribute("href", "https://example.com/item?a=1&b=2");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
});

test("сокращает подпись длинного URL, сохраняя полный адрес", () => {
  const url = "https://example.com/?value=" + "a".repeat(150);
  render(<MessageText content={url} />);
  const link = screen.getByRole("link");
  expect(link).toHaveAttribute("href", url);
  expect(link.textContent!.length).toBeLessThanOrEqual(80);
});

test("сохраняет упоминания рядом со ссылками и не исполняет HTML", () => {
  const { container } = render(<MessageText content="" parts={[
    { text: "@Анна", user_id: "U1", is_self: true },
    { text: ' <https://example.com|<img src=x>> <javascript:alert(1)|Опасно>' },
  ]} />);
  expect(screen.getByTitle("Упоминание вас")).toBeInTheDocument();
  expect(container.querySelector("img")).toBeNull();
  expect(screen.getAllByRole("link")).toHaveLength(1);
  expect(screen.getByRole("link")).toHaveAttribute("href", "https://example.com");
});

test("редактор сохраняет исходные конструкции Slack", () => {
  const content = "<https://example.com|Задача>";
  render(<MessageText content={content} editing />);
  expect(screen.queryByRole("link")).toBeNull();
  expect(screen.getByText(content)).toBeInTheDocument();
});

test("отделяет код, сохраняя переносы и упоминания вокруг блока", () => {
  const { container } = render(<MessageText content="" parts={[
    { text: "@Анна", user_id: "U1", is_self: true },
    { text: "\n```  x = 1\nhttps://example.com " },
    { text: "@Иван", user_id: "U2" },
    { text: "```\n<https://example.com|Задача>" },
  ]} />);
  expect(container.querySelector("pre code")?.textContent).toBe("  x = 1\nhttps://example.com @Иван");
  expect(container.querySelector("pre a, pre .bg-info-tint")).toBeNull();
  expect(screen.getByTitle("Упоминание вас")).toBeInTheDocument();
  expect(screen.getAllByRole("link")).toHaveLength(1);
});

test("незакрытый блок сохраняет текст и не исполняет HTML", () => {
  const { container } = render(<MessageText content={'до ```<img src=x>\n  текст'} />);
  expect(container.querySelector("pre")?.textContent).toBe("<img src=x>\n  текст");
  expect(container.querySelector("img")).toBeNull();
});

test("Slack email отображается безопасной ссылкой", () => {
  render(<MessageText content="<mailto:anna@example.com|Почта>" />);
  expect(screen.getByRole("link", { name: "Почта" })).toHaveAttribute("href", "mailto:anna@example.com");
});

test("сохраняет несколько блоков кода и текст между ними", () => {
  const { container } = render(<MessageText content={"Первый ```a\n  b``` Между ```c``` Последний"} />);
  expect([...container.querySelectorAll("pre code")].map(code => code.textContent)).toEqual(["a\n  b", "c"]);
  expect(container).toHaveTextContent("Между");
  expect(container).toHaveTextContent("Последний");
});

test("отображает emoji и inline-код, не меняя код", () => {
  const { container } = render(<MessageText content={":smiling_face_with_tear: `:smile: https://example.com`"} />);
  expect(container).toHaveTextContent("🥲");
  expect(container.querySelector("code")?.textContent).toBe(":smile: https://example.com");
  expect(container.querySelector("code a")).toBeNull();
});

test("показывает таблицу отдельным элементом", () => {
  render(<MessageText content={"Итоги\n\n| Имя | Число |\n| --- | --- |\n| Кейс | 10 |"} />);
  expect(screen.getByRole("table")).toHaveTextContent("Кейс");
  expect(screen.getByRole("columnheader", {name: "Имя"})).toBeInTheDocument();
});

test("inline-код охватывает несколько частей, включая упоминание", () => {
  const { container } = render(<MessageText content="До `@Илья` после" parts={[
    { text: "До `" }, { text: "@Илья", user_id: "U1", is_self: true }, { text: "` после" },
  ]} />);
  expect(container.querySelector("code")?.textContent).toBe("@Илья");
  expect(screen.queryByTitle("Упоминание вас")).toBeNull();
  expect(container.querySelectorAll("p")).toHaveLength(1);
  expect(container).toHaveTextContent("До @Илья после");
});

test("редактор сохраняет переводы строк без блочных обёрток", () => {
  const text = "Длинный текст\n@Иван\n\n";
  const { container } = render(<MessageText content={text} parts={[
    { text: "Длинный текст\n" }, { text: "@Иван", user_id: "U1" }, { text: "\n\n" },
  ]} editing />);
  expect(container.textContent).toBe(text);
  expect(container.querySelector("div, p, br")).toBeNull();
  expect(container.querySelector("span")).toHaveTextContent("@Иван");
});
