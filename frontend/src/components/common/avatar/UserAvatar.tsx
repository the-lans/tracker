import { useState } from "react";
import { USER_AVATAR_GRADIENT } from "@/styles/classes";
import { cn, initialsFromEmail } from "@/lib/utils";

const SIZE_CLASS = {
  md: "size-[34px] text-body-lg",
  lg: "size-12 text-title",
} as const;

/** Общий аватар: изображение с запасными инициалами имени или e-mail. */
export function UserAvatar({
  email,
  name,
  imageUrl,
  size = "md",
  className,
}: {
  email?: string | null;
  name?: string | null;
  imageUrl?: string | null;
  size?: keyof typeof SIZE_CLASS;
  className?: string;
}) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const words = name?.trim().split(/\s+/).filter(Boolean) ?? [];
  const initials = words.length > 1
    ? (words[0]![0]! + words[words.length - 1]![0]!).toUpperCase()
    : name?.slice(0, 2).toUpperCase() ?? (email ? initialsFromEmail(email) : "?");
  return (
    <div
      aria-hidden
      className={cn(
        "flex shrink-0 items-center justify-center overflow-hidden rounded-full font-extrabold",
        USER_AVATAR_GRADIENT,
        SIZE_CLASS[size],
        className,
      )}
    >
      {imageUrl && imageUrl !== failedUrl ? (
        <img src={imageUrl} alt="" className="size-full object-cover" loading="lazy"
          referrerPolicy="no-referrer" onError={() => setFailedUrl(imageUrl)} />
      ) : initials}
    </div>
  );
}
