import { fireEvent, screen, within } from "@testing-library/react";
import { expect } from "vitest";
import { MessageReactions } from "@/components/common/feedback/MessageReactions";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

test("показывает реакции и количество без кнопок изменения", () => {
  renderWithProviders(<MessageReactions reactions={[{ name: "thumbsup", count: 15 }, { name: "custom_release", count: 2 }]} />);
  const list = screen.getByRole("list", { name: "Реакции из Slack" });
  expect(within(list).getByLabelText("thumbsup: 15")).toHaveTextContent("👍15");
  expect(within(list).getByLabelText("custom_release: 2")).toHaveTextContent(":custom_release:2");
  expect(within(list).queryByRole("button")).not.toBeInTheDocument();
});

test("обновляет количество, поддерживает оттенок кожи и скрывает пустые реакции", () => {
  const { rerender } = renderWithProviders(<MessageReactions reactions={[{ name: "thumbsup::skin-tone-3", count: 2 }]} />);
  expect(screen.getByText("👍🏼")).toBeInTheDocument();
  rerender(<MessageReactions reactions={[{ name: "thumbsup::skin-tone-3", count: 1 }]} />);
  expect(screen.getByLabelText("thumbsup::skin-tone-3: 1")).toBeInTheDocument();
  rerender(<MessageReactions reactions={[]} />);
  expect(screen.queryByRole("list")).not.toBeInTheDocument();
});

test("показывает пользовательскую картинку и возвращается к имени при ошибке", () => {
  const { container } = renderWithProviders(<MessageReactions reactions={[{ name: "release_ready", count: 2, image_url: "https://emoji.slack-edge.com/T1/ready.png" }]} />);
  const image = container.querySelector("img")!;
  expect(image).toHaveAttribute("src", "https://emoji.slack-edge.com/T1/ready.png");
  expect(image).toHaveAttribute("referrerpolicy", "no-referrer");
  fireEvent.error(image);
  expect(screen.getByText(":release_ready:")).toBeInTheDocument();
});

test("алиас стандартного emoji и редкие стандартные emoji доступны локально", () => {
  renderWithProviders(<MessageReactions reactions={[{ name: "approval", emoji_name: "thumbsup", count: 1 }, { name: "octopus", count: 2 }]} />);
  expect(screen.getByText("👍")).toBeInTheDocument();
  expect(screen.getByText("🐙")).toBeInTheDocument();
});
