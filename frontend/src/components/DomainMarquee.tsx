"use client";

import React from "react";
import { useReveal } from "@/components/Reveal";

const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

const DOMAINS = [
  "Sanitary & Bathware",
  "College Admission Desk",
  "Bike Service Center",
  "Dental Clinic",
  "Freight Dispatch",
  "Fitness Studio",
  "Restaurant Counter",
  "Kirana & Wholesale",
  "Coaching Institute",
  "Salon & Spa",
  "Hotel Front Desk",
  "Pharmacy Helpline",
];

const Row: React.FC<{ hidden?: boolean }> = ({ hidden }) => (
  <div className="flex shrink-0 items-center gap-3 pr-3" aria-hidden={hidden || undefined}>
    {DOMAINS.map((d, i) => (
      <span
        key={`${d}-${hidden ? "b" : "a"}`}
        className="hover-glow hover-lift flex cursor-default items-center gap-2.5 rounded-full bg-white/[0.04] px-4 py-2 text-xs text-zinc-400 ring-1 ring-white/10 hover:text-white hover:ring-white/30"
      >
        <span className="text-[9px] tracking-[0.18em] text-zinc-600" style={MONO}>
          {String(i + 1).padStart(2, "0")}
        </span>
        <span className="whitespace-nowrap">{d}</span>
      </span>
    ))}
  </div>
);

export const DomainMarquee: React.FC = () => {
  const reveal = useReveal<HTMLDivElement>({ delay: 100, y: 28 });

  return (
    <div ref={reveal.ref} style={reveal.style} className="mt-12">
      <div className="mb-4 flex items-center justify-center gap-3">
        <span aria-hidden="true" className="h-px w-10 bg-gradient-to-r from-transparent to-[#C8CCD4]/50" />
        <span className="telemetry">ONE ENGINE // ANY BUSINESS</span>
        <span aria-hidden="true" className="h-px w-10 bg-gradient-to-l from-transparent to-[#C8CCD4]/50" />
      </div>

      <div
        className="vx-marquee overflow-hidden py-2"
        style={{
          WebkitMaskImage: "linear-gradient(90deg, transparent, #000 12%, #000 88%, transparent)",
          maskImage: "linear-gradient(90deg, transparent, #000 12%, #000 88%, transparent)",
        }}
      >
        <div className="vx-marquee-track">
          <Row />
          <Row hidden />
        </div>
      </div>
    </div>
  );
};

export default DomainMarquee;
