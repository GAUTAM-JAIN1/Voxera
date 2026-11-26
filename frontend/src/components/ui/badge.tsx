import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full text-[11px] font-mono font-medium tracking-tight border transition-colors select-none",
  {
    variants: {
      variant: {
        default:
          "bg-[#121215] text-[#FAFAFA] border-[rgba(255,255,255,0.08)]",
        passed:
          "bg-emerald-950/30 text-emerald-400 border-emerald-500/25",
        failed:
          "bg-rose-950/30 text-rose-400 border-rose-500/25",
        patching:
          "bg-amber-950/30 text-amber-400 border-amber-500/25",
        running:
          "bg-blue-950/30 text-blue-400 border-blue-500/25 animate-pulse",
        outline:
          "bg-transparent text-[#8E8E93] border-[rgba(255,255,255,0.08)]",
      },
    },
    defaultVariants: {
      variant: "default",
    },
  }
);

export interface BadgeProps
  extends React.HTMLAttributes<HTMLDivElement>,
    VariantProps<typeof badgeVariants> {}

function Badge({ className, variant, ...props }: BadgeProps) {
  return (
    <div className={cn(badgeVariants({ variant }), className)} {...props} />
  );
}

export { Badge, badgeVariants };

