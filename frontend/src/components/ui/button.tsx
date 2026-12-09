import { forwardRef, type ButtonHTMLAttributes } from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const COMPACT_ACTION_BUTTON =
  "touch-hit size-7 min-h-0! min-w-0! shrink-0 p-0 text-small [&_svg]:size-3.5 [&_[data-button-label]]:hidden";

const buttonVariants = cva(
  "inline-flex touch-target items-center justify-center gap-2 whitespace-nowrap rounded-md text-sm font-bold transition-colors disabled:pointer-events-none disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent [&_svg]:size-4 [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        primary: "bg-accent text-on-accent hover:bg-accent-hov",
        secondary:
          "bg-surface text-text border border-border hover:bg-surface-2",
        ghost: "text-text-2 hover:bg-surface-2 hover:text-text",
        danger: "bg-danger text-on-danger hover:opacity-90",
        outline: "border border-border bg-transparent text-text hover:bg-surface-2",
      },
      size: {
        default: "h-10 px-4 short:h-9",
        sm: "h-9 px-3 text-body short:h-8",
        compact: "touch-hit h-8 min-h-0! px-2 text-small short:h-8",
        icon: "h-9 w-9 p-0 short:h-8 short:w-8",
        responsive: `${COMPACT_ACTION_BUTTON} lg:w-auto lg:pl-2 lg:pr-3 lg:[&_[data-button-label]]:inline`,
        containerResponsive: `${COMPACT_ACTION_BUTTON} @min-[600px]:w-auto @min-[600px]:pl-2 @min-[600px]:pr-3 @min-[600px]:[&_[data-button-label]]:inline`,
      },
    },
    defaultVariants: {
      variant: "primary",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  asChild?: boolean;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, asChild = false, ...props }, ref) => {
    const Comp = asChild ? Slot : "button";
    return (
      <Comp className={cn(buttonVariants({ variant, size, className }))} ref={ref} {...props} />
    );
  },
);
Button.displayName = "Button";
