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
