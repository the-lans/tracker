import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { FieldActions } from "./FieldActions";

test("нижняя ручка закрепляет верх поля, даже когда действия выше поля", () => {
  const { rerender } = render(<FieldActions resizePosition="bottom" actions={<button>Действие</button>}><textarea aria-label="Поле" /></FieldActions>);
  const row = () => screen.getByLabelText("Поле").parentElement!.parentElement!;
  expect(row()).toHaveClass("items-start");
  expect(row()).not.toHaveClass("items-end");
  rerender(<FieldActions resizePosition="top" actions={<button>Действие</button>}><textarea aria-label="Поле" /></FieldActions>);
  expect(row()).toHaveClass("items-end");
  expect(row()).not.toHaveClass("items-start");
});
