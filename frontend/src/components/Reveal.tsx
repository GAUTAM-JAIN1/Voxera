"use client";

import React, { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";

export interface RevealOptions {
  delay?: number;
  y?: number;
  blur?: number;
  scale?: number;
  duration?: number;
}

type Phase = "visible" | "hidden" | "in" | "done";

export function useReveal<T extends HTMLElement = HTMLDivElement>({
  delay = 0,
  y = 36,
  blur = 0,
  scale = 0.97,
  duration = 900,
}: RevealOptions = {}) {
  const ref = useRef<T | null>(null);
  const [phase, setPhase] = useState<Phase>("visible");

  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    // Already on screen at load: leave it visible (hero uses CSS entrances).
    if (el.getBoundingClientRect().top < window.innerHeight * 0.92) return;

    setPhase("hidden");
    let timer: number | undefined;
    const io = new IntersectionObserver(
      ([entry]) => {
        if (!entry.isIntersecting) return;
        io.disconnect();
        setPhase("in");
        timer = window.setTimeout(() => setPhase("done"), delay + duration + 80);
      },
      { threshold: 0.12, rootMargin: "0px 0px -6% 0px" }
    );
    io.observe(el);

    return () => {
      io.disconnect();
      if (timer) window.clearTimeout(timer);
    };
  }, [delay, duration]);

  let style: CSSProperties = {};
  if (phase === "hidden") {
    style = {
      opacity: 0,
      transform: `translate3d(0, ${y}px, 0) scale(${scale})`,
      filter: blur ? `blur(${blur}px)` : undefined,
      willChange: "transform, opacity",
    };
  } else if (phase === "in") {
    const tr = (prop: string) => `${prop} ${duration}ms var(--ease-out) ${delay}ms`;
    style = {
      opacity: 1,
      transform: "translate3d(0, 0, 0) scale(1)",
      filter: blur ? "blur(0px)" : undefined,
      transition: [tr("opacity"), tr("transform"), blur ? tr("filter") : ""].filter(Boolean).join(", "),
    };
  }

  return { ref, style };
}

interface RevealProps extends RevealOptions {
  children: ReactNode;
  className?: string;
}

export const Reveal: React.FC<RevealProps> = ({ children, className, ...opts }) => {
  const r = useReveal<HTMLDivElement>(opts);
  return (
    <div ref={r.ref} style={r.style} className={className}>
      {children}
    </div>
  );
};

export default Reveal;
