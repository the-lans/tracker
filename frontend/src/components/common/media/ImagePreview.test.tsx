import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect } from "vitest";
import { ImageAttachment } from "@/components/common/media/ImagePreview";
import { test } from "@/test/fixtures";
import { renderWithProviders } from "@/test/renderWithProviders";

function renderImage() {
  return renderWithProviders(<ImageAttachment name="макет.png" previewUrl="/preview" downloadUrl="/download" />);
}

describe("ImageAttachment", () => {
  test("открывает предпросмотр и возвращает фокус после Escape", async () => {
    const { user } = renderImage();
    const trigger = screen.getByRole("button", { name: "Открыть изображение макет.png" });
    await user.click(trigger);
    const dialog = screen.getByRole("dialog", { name: "макет.png" });
    expect(within(dialog).getByRole("img", { name: "макет.png" })).toHaveAttribute("src", "/preview");
    expect(within(dialog).getByRole("link", { name: "Скачать изображение" })).toHaveAttribute("href", "/download");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  test("при ошибке миниатюры оставляет ссылку на файл", () => {
    renderImage();
    fireEvent.error(screen.getByRole("img", { name: "Миниатюра: макет.png" }));
    expect(screen.queryByRole("button", { name: "Открыть изображение макет.png" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "макет.png" })).toHaveAttribute("href", "/download");
  });

  test("при повреждении картинки в диалоге показывает ссылку для скачивания", async () => {
    const { user } = renderImage();
    await user.click(screen.getByRole("button", { name: "Открыть изображение макет.png" }));
    const dialog = screen.getByRole("dialog");
    fireEvent.error(within(dialog).getByRole("img", { name: "макет.png" }));
    expect(within(dialog).getByText("Не удалось открыть изображение.")).toBeVisible();
    expect(within(dialog).getByRole("link", { name: "Скачать макет.png" })).toHaveAttribute("href", "/download");
  });
});
