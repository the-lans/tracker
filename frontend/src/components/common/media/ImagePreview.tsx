import { useState } from "react";
import { Download, Maximize2 } from "lucide-react";
import {
  Dialog, DialogTrigger, DialogContent, DialogHeader, DialogTitle,
  DialogDescription, DialogFooter,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";

/** Изображение для общего просмотрщика; ошибка не оставляет битую картинку. */
export function ImagePreview({ src, name, downloadUrl }: {
  src: string;
  name: string;
  downloadUrl?: string;
}) {
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  if (failedUrl === src) {
    return (
      <div role="status" className="p-4 text-small text-text-3">
        Не удалось открыть изображение.
        {downloadUrl && (
          <a className="ml-1 text-accent underline" href={downloadUrl} download>
            Скачать {name}
          </a>
        )}
      </div>
    );
  }
  return (
    <img src={src} alt={name} onError={() => setFailedUrl(src)}
      referrerPolicy="no-referrer" className="mx-auto max-h-[60vh] max-w-full object-contain" />
  );
}

/** Миниатюра и общий диалог. Ссылка сохраняется при любом результате загрузки. */
export function ImageAttachment({ name, previewUrl, downloadUrl }: {
  name: string;
  previewUrl: string;
  downloadUrl: string;
}) {
  const [open, setOpen] = useState(false);
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <div className="my-2 min-w-0">
        {failedUrl !== previewUrl && (
          <DialogTrigger asChild>
            <button type="button" aria-label={`Открыть изображение ${name}`}
              className="relative mb-1 block max-w-full overflow-hidden rounded-md border border-border bg-surface-2 p-1 focus-visible:outline-2 focus-visible:outline-accent">
              <img src={previewUrl} alt={`Миниатюра: ${name}`} loading="lazy"
                referrerPolicy="no-referrer" onError={() => setFailedUrl(previewUrl)}
                className="max-h-40 max-w-full object-contain" />
              <Maximize2 aria-hidden="true" className="pointer-events-none absolute bottom-2 right-2 size-5 rounded bg-surface/90 p-0.5 text-text-2" />
            </button>
          </DialogTrigger>
        )}
        <a className="break-all text-accent underline" href={downloadUrl} download>{name}</a>
        <DialogContent className="flex max-h-[90vh] max-w-5xl flex-col overflow-hidden">
          <DialogHeader>
            <DialogTitle className="break-all">{name}</DialogTitle>
            <DialogDescription className="sr-only">Предпросмотр изображения из сообщения</DialogDescription>
          </DialogHeader>
          <div className="min-h-0 flex-1 overflow-auto">
            {open && <ImagePreview src={previewUrl} name={name} downloadUrl={downloadUrl} />}
          </div>
          <DialogFooter>
            <Button asChild variant="secondary">
              <a href={downloadUrl} download><Download aria-hidden="true" /> Скачать изображение</a>
            </Button>
          </DialogFooter>
        </DialogContent>
      </div>
    </Dialog>
  );
}
