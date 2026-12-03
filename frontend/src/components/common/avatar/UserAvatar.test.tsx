import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { UserAvatar } from "@/components/common/avatar/UserAvatar";

describe("UserAvatar", () => {
  it("сохраняет инициалы email и показывает инициалы имени", () => {
    const { rerender } = render(<UserAvatar email="ivan.petrov@example.com" />);
    expect(screen.getByText("IP")).toBeInTheDocument();
    rerender(<UserAvatar name="Анна Иванова" />);
    expect(screen.getByText("АИ")).toBeInTheDocument();
  });

  it("показывает фото и возвращается к инициалам при ошибке", () => {
    const { container, rerender } = render(<UserAvatar name="Анна Иванова" imageUrl="https://avatars.slack-edge.com/a.png" />);
    const image = container.querySelector("img")!;
    expect(image).toHaveAttribute("referrerpolicy", "no-referrer");
    fireEvent.error(image);
    expect(screen.getByText("АИ")).toBeInTheDocument();
    rerender(<UserAvatar name="Анна Иванова" imageUrl="https://avatars.slack-edge.com/new.png" />);
    expect(container.querySelector("img")).toHaveAttribute("src", "https://avatars.slack-edge.com/new.png");
  });
});
