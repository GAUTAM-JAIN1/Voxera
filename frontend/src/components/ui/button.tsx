import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const buttonVariants = cva(
  "inline-flex items-center justify-center gap-2 whitespace-nowrap rounded-lg text-xs font-medium tracking-tight transition-all duration-150 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-white/40 disabled:pointer-events-none disabled:opacity-40 cursor-pointer select-none",
  {
    variants: {
      variant: {
        primary:
          "bg-[#FAFAFA] text-[#050505] hover:bg-[#E5E5E5] active:scale-[0.98] shadow-sm font-semibold",
        secondary:
          "bg-[#121215] text-[#FAFAFA] border border-[rgba(255,255,255,0.08)] hover:bg-[#18181D] hover:border-[rgba(255,255,255,0.22)] active:scale-[0.98]",
        ghost:
          "text-[#8E8E93] hover:text-[#FAFAFA] hover:bg-[#121215] active:scale-[0.98]",
        danger:
          "bg-rose-950/20 text-rose-300 border border-rose-500/30 hover:bg-rose-950/40 hover:border-rose-500/50 active:scale-[0.98]",
      },
      size: {
        default: "h-8 px-3.5 py-1.5",
        sm: "h-7 px-2.5 text-[11px] rounded-md",
        lg: "h-9 px-4 text-sm rounded-lg",
        icon: "h-8 w-8 p-0 rounded-lg",
      },
    },
    defaultVariants: {
      variant: "primary",
      size: "default",
    },
  }
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  asChild?: boolean;
}

const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, asChild = false, ...props }, ref) => {
    const Comp = asChild ? Slot : "button";
    return (
      <Comp
        className={cn(buttonVariants({ variant, size, className }))}
        ref={ref}
        {...props}
      />
    );
  }
);
Button.displayName = "Button";

export { Button, buttonVariants };

