"use client";

import React, { useEffect, useRef } from "react";
import { useVoxeraStore } from "@/store/useVoxeraStore";

interface CarbonBackdropProps {
  developerMode?: boolean;
}

const MAX_SHIFT = 10;
const HAIR_SHIFT = 4;
const AURA_SHIFT = 22;
const SLAB_SIZE = "clamp(280px, 46vmin, 680px)";
const HOVER_SELECTOR = ".btn-glass, .btn-white, .hover-glow";

function hairlineGradient(angle: number, stops: Array<[number, number]>): string {
  const parts: string[] = ["transparent 0%"];
  for (const [pos, a] of stops) {
    parts.push(
      `transparent calc(${pos}% - 0.5px)`,
      `rgba(250,250,250,${a}) calc(${pos}% - 0.5px)`,
      `rgba(250,250,250,${a}) calc(${pos}% + 0.5px)`,
      `transparent calc(${pos}% + 0.5px)`
    );
  }
  parts.push("transparent 100%");
  return `linear-gradient(${angle}deg, ${parts.join(", ")})`;
}

const HAIRLINES_BG = [
  hairlineGradient(135, [
    [11, 0.05],
    [14, 0.025],
    [86, 0.025],
    [89, 0.05],
  ]),
  hairlineGradient(45, [
    [7, 0.035],
    [22, 0.04],
    [78, 0.04],
    [93, 0.035],
  ]),
].join(", ");

const SLAB_LAYERS: Array<{ clip: string; background: string }> = [
  {
    clip: "polygon(0 0, 62% 0, 0 62%)",
    background: "linear-gradient(135deg, #1a1c22 0%, #101115 70%, #0a0b0e 100%)",
  },
  {
    clip: "polygon(64% 0, 80% 0, 0 80%, 0 64%)",
    background:
      "repeating-linear-gradient(135deg, rgba(255,255,255,0.10) 0 1px, rgba(0,0,0,0.12) 1px 3px), linear-gradient(45deg, #5a5f69 0%, #c8ccd4 35%, #9399a3 60%, #d6dae1 85%, #6a6f79 100%)",
  },
  {
    clip: "polygon(82% 0, 88% 0, 0 88%, 0 82%)",
    background: "linear-gradient(45deg, #15161b, #1d1f26)",
  },
  {
    clip: "polygon(90% 0, 90.6% 0, 0 90.6%, 0 90%)",
    background: "rgba(250,250,250,0.5)",
  },
  {
    clip: "polygon(93% 0, 96% 0, 0 96%, 0 93%)",
    background: "linear-gradient(45deg, rgba(138,143,153,0.1), rgba(200,204,212,0.35), rgba(138,143,153,0.1))",
  },
];

const SlabStack: React.FC = () => (
  <>
    {SLAB_LAYERS.map((layer, i) => (
      <div key={i} className="absolute inset-0" style={{ clipPath: layer.clip, background: layer.background }} />
    ))}
  </>
);

const pad = (n: number) => String(Math.max(0, Math.round(n))).padStart(4, "0");

const AURA_CSS = `
@keyframes vx-drift-a { 0%,100% { transform: translate3d(0,0,0) scale(1); } 50% { transform: translate3d(70px,44px,0) scale(1.14); } }
@keyframes vx-drift-b { 0%,100% { transform: translate3d(0,0,0) scale(1); } 50% { transform: translate3d(-80px,56px,0) scale(0.92); } }
@keyframes vx-drift-c { 0%,100% { transform: translate3d(0,0,0) scale(1); } 50% { transform: translate3d(46px,-64px,0) scale(1.1); } }
@keyframes vx-caustic { to { transform: rotate(360deg); } }
.vx-aura { position: absolute; border-radius: 9999px; will-change: transform; }
@media (prefers-reduced-motion: reduce) { .vx-aura, .vx-caustic-spin { animation: none !important; } }
`;

export const CarbonBackdrop: React.FC<CarbonBackdropProps> = ({ developerMode = false }) => {
  const theme = useVoxeraStore((s) => s.theme);
  const isLight = theme === "light";

  const tlRef = useRef<HTMLDivElement | null>(null);
  const brRef = useRef<HTMLDivElement | null>(null);
  const linesRef = useRef<HTMLDivElement | null>(null);
  const auraRef = useRef<HTMLDivElement | null>(null);
  const lightRef = useRef<HTMLDivElement | null>(null);
  const coordRef = useRef<HTMLSpanElement | null>(null);

  useEffect(() => {
    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    const target = { x: 0, y: 0 };
    const cur = { x: 0, y: 0 };
    const light = { x: window.innerWidth / 2, y: window.innerHeight / 2 };
    const ptr = {
      x: window.innerWidth / 2,
      y: window.innerHeight / 2,
      target: null as EventTarget | null,
      dirty: false,
    };
    let magnet: HTMLElement | null = null;
    let raf = 0;
    let running = false;

    const dropMagnet = () => {
      if (magnet) {
        magnet.style.removeProperty("--tx");
        magnet.style.removeProperty("--ty");
        magnet = null;
      }
    };

    const tick = () => {
      cur.x += (target.x - cur.x) * 0.07;
      cur.y += (target.y - cur.y) * 0.07;
      light.x += (ptr.x - light.x) * 0.12;
      light.y += (ptr.y - light.y) * 0.12;

      const sx = cur.x * MAX_SHIFT;
      const sy = cur.y * MAX_SHIFT;
      if (tlRef.current) tlRef.current.style.transform = `translate3d(${sx.toFixed(2)}px, ${sy.toFixed(2)}px, 0)`;
      if (brRef.current) brRef.current.style.transform = `translate3d(${(-sx).toFixed(2)}px, ${(-sy).toFixed(2)}px, 0)`;
      if (linesRef.current) {
        linesRef.current.style.transform = `translate3d(${(-cur.x * HAIR_SHIFT).toFixed(2)}px, ${(-cur.y * HAIR_SHIFT).toFixed(2)}px, 0)`;
      }
      if (auraRef.current) {
        auraRef.current.style.transform = `translate3d(${(-cur.x * AURA_SHIFT).toFixed(2)}px, ${(-cur.y * AURA_SHIFT).toFixed(2)}px, 0)`;
      }
      if (lightRef.current) {
        lightRef.current.style.transform = `translate3d(${light.x.toFixed(1)}px, ${light.y.toFixed(1)}px, 0)`;
      }

      if (ptr.dirty) {
        ptr.dirty = false;
        if (coordRef.current) coordRef.current.textContent = `CRSR  X ${pad(ptr.x)}  Y ${pad(ptr.y)}`;
        const el = ptr.target instanceof Element ? ptr.target : null;

        // glass panel sheen
        const panel = el?.closest(".glass-panel, .glass-panel-elevated") as HTMLElement | null;
        if (panel) {
          const r = panel.getBoundingClientRect();
          panel.style.setProperty("--mx", `${(ptr.x - r.left).toFixed(1)}px`);
          panel.style.setProperty("--my", `${(ptr.y - r.top).toFixed(1)}px`);
        }

        // hover spotlight inside the exact option under the cursor
        const hov = el?.closest(HOVER_SELECTOR) as HTMLElement | null;
        if (hov) {
          const r = hov.getBoundingClientRect();
          hov.style.setProperty("--hx", `${(ptr.x - r.left).toFixed(1)}px`);
          hov.style.setProperty("--hy", `${(ptr.y - r.top).toFixed(1)}px`);
        }
      }

      const settled =
        Math.abs(target.x - cur.x) < 0.001 &&
        Math.abs(target.y - cur.y) < 0.001 &&
        Math.abs(ptr.x - light.x) < 0.4 &&
        Math.abs(ptr.y - light.y) < 0.4;
      if (settled) {
        running = false;
        raf = 0;
        return;
      }
      raf = requestAnimationFrame(tick);
    };

    const kick = () => {
      if (!running) {
        running = true;
        raf = requestAnimationFrame(tick);
      }
    };

    const onMove = (e: PointerEvent) => {
      if (!reduce) {
        target.x = (e.clientX / window.innerWidth - 0.5) * 2;
        target.y = (e.clientY / window.innerHeight - 0.5) * 2;
        if (lightRef.current) lightRef.current.style.opacity = "1";

        // magnetic pull on [data-magnetic] controls
        const el = e.target instanceof Element ? e.target : null;
        const m = (el?.closest("[data-magnetic]") as HTMLElement | null) ?? null;
        if (m !== magnet) {
          dropMagnet();
          magnet = m;
        }
        if (m && !(m as HTMLButtonElement).disabled) {
          const r = m.getBoundingClientRect();
          const dx = (e.clientX - (r.left + r.width / 2)) / r.width;
          const dy = (e.clientY - (r.top + r.height / 2)) / r.height;
          m.style.setProperty("--tx", `${(dx * 14).toFixed(1)}px`);
          m.style.setProperty("--ty", `${(dy * 10).toFixed(1)}px`);
        }
      }
      ptr.x = e.clientX;
      ptr.y = e.clientY;
      ptr.target = e.target;
      ptr.dirty = true;
      kick();
    };

    const onLeave = () => {
      target.x = 0;
      target.y = 0;
      dropMagnet();
      if (lightRef.current) lightRef.current.style.opacity = "0";
      kick();
    };

    window.addEventListener("pointermove", onMove, { passive: true });
    document.documentElement.addEventListener("mouseleave", onLeave);

    return () => {
      window.removeEventListener("pointermove", onMove);
      document.documentElement.removeEventListener("mouseleave", onLeave);
      dropMagnet();
      if (raf) cancelAnimationFrame(raf);
    };
  }, []);

  return (
    <div
      aria-hidden="true"
      className="pointer-events-none fixed inset-0 -z-10 overflow-hidden"
      style={{
        backgroundColor: isLight ? "#EEF0F4" : "#060608",
        backgroundImage: isLight
          ? "radial-gradient(ellipse at 50% 28%, rgba(255,255,255,0.88) 0%, rgba(222,228,238,0.45) 65%)"
          : "radial-gradient(ellipse at 50% 28%, rgba(20,22,28,0.35) 0%, rgba(6,6,8,0) 65%)",
        transition: "background-color 200ms ease",
      }}
    >
      <style>{AURA_CSS}</style>

      {/* Ambient drifting silver light (what the frosted glass blurs) */}
      <div ref={auraRef} className="absolute inset-0 will-change-transform">
        <div
          className="vx-aura"
          style={{
            left: "8%",
            top: "10%",
            width: "60vmin",
            height: "60vmin",
            background: isLight
              ? "radial-gradient(circle, rgba(255,255,255,0.75) 0%, rgba(200,208,222,0.25) 44%, transparent 70%)"
              : "radial-gradient(circle, rgba(200,204,212,0.12) 0%, rgba(200,204,212,0.04) 44%, transparent 70%)",
            animation: "vx-drift-a 32s ease-in-out infinite",
          }}
        />
        <div
          className="vx-aura"
          style={{
            right: "4%",
            top: "28%",
            width: "54vmin",
            height: "54vmin",
            background: isLight
              ? "radial-gradient(circle, rgba(255,255,255,0.65) 0%, rgba(180,190,205,0.20) 46%, transparent 70%)"
              : "radial-gradient(circle, rgba(200,204,212,0.10) 0%, rgba(200,204,212,0.03) 46%, transparent 70%)",
            animation: "vx-drift-b 41s ease-in-out infinite",
          }}
        />
        <div
          className="vx-aura"
          style={{
            left: "30%",
            bottom: "-14%",
            width: "66vmin",
            height: "66vmin",
            background: isLight
              ? "radial-gradient(circle, rgba(255,255,255,0.70) 0%, rgba(210,216,228,0.22) 46%, transparent 70%)"
              : "radial-gradient(circle, rgba(200,204,212,0.11) 0%, rgba(138,143,153,0.03) 46%, transparent 70%)",
            animation: "vx-drift-c 47s ease-in-out infinite",
          }}
        />
        <div
          className="absolute"
          style={{
            left: "50%",
            top: "42%",
            width: "150vmax",
            height: "150vmax",
            transform: "translate(-50%, -50%)",
            WebkitMaskImage: "radial-gradient(circle, #000 0%, transparent 58%)",
            maskImage: "radial-gradient(circle, #000 0%, transparent 58%)",
          }}
        >
          <div
            className="vx-caustic-spin h-full w-full"
            style={{
              background: isLight
                ? "conic-gradient(from 0deg at 50% 50%, transparent 0deg, rgba(255,255,255,0.4) 38deg, transparent 92deg, rgba(255,255,255,0.25) 190deg, transparent 262deg, rgba(255,255,255,0.3) 320deg, transparent 360deg)"
                : "conic-gradient(from 0deg at 50% 50%, transparent 0deg, rgba(200,204,212,0.045) 38deg, transparent 92deg, rgba(250,250,250,0.035) 190deg, transparent 262deg, rgba(200,204,212,0.03) 320deg, transparent 360deg)",
              animation: "vx-caustic 110s linear infinite",
            }}
          />
        </div>
      </div>

      {/* Cursor light: follows the mouse (lerped), glass refracts it */}
      <div
        ref={lightRef}
        className="absolute left-0 top-0 will-change-transform"
        style={{
          width: 620,
          height: 620,
          marginLeft: -310,
          marginTop: -310,
          opacity: 0,
          transition: "opacity 700ms ease",
          background: isLight
            ? "radial-gradient(circle, rgba(255,255,255,0.60) 0%, rgba(220,226,238,0.20) 38%, transparent 68%)"
            : "radial-gradient(circle, rgba(220,224,232,0.12) 0%, rgba(200,204,212,0.035) 38%, transparent 68%)",
        }}
      />

      {/* Blueprint micro-grid & precision architectural crosshairs (Developer mode) */}
      <div
        className="pointer-events-none absolute inset-0"
        style={{
          opacity: developerMode ? 1 : 0,
          transition: "opacity 600ms cubic-bezier(0.16, 1, 0.3, 1)",
        }}
      >
        {/* Major architectural grid lines (128px) & minor tick lines (32px) */}
        <div
          className="absolute inset-0"
          style={{
            backgroundImage: isLight
              ? [
                  "linear-gradient(rgba(15,23,42,0.09) 1px, transparent 1px)",
                  "linear-gradient(90deg, rgba(15,23,42,0.09) 1px, transparent 1px)",
                  "linear-gradient(rgba(15,23,42,0.035) 1px, transparent 1px)",
                  "linear-gradient(90deg, rgba(15,23,42,0.035) 1px, transparent 1px)",
                ].join(", ")
              : [
                  "linear-gradient(rgba(255,255,255,0.05) 1px, transparent 1px)",
                  "linear-gradient(90deg, rgba(255,255,255,0.05) 1px, transparent 1px)",
                  "linear-gradient(rgba(255,255,255,0.02) 1px, transparent 1px)",
                  "linear-gradient(90deg, rgba(255,255,255,0.02) 1px, transparent 1px)",
                ].join(", "),
            backgroundSize: "128px 128px, 128px 128px, 32px 32px, 32px 32px",
            WebkitMaskImage: "radial-gradient(ellipse at 50% 40%, #000 40%, transparent 95%)",
            maskImage: "radial-gradient(ellipse at 50% 40%, #000 40%, transparent 95%)",
          }}
        />

        {/* Precision corner crosshairs */}
        <div className={`absolute top-6 left-6 ${isLight ? "text-slate-600/70" : "text-white/30"}`} aria-hidden="true">
          <svg className="h-4 w-4" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1">
            <path d="M8 0v16M0 8h16" />
          </svg>
        </div>
        <div className={`absolute top-6 right-6 ${isLight ? "text-slate-600/70" : "text-white/30"}`} aria-hidden="true">
          <svg className="h-4 w-4" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1">
            <path d="M8 0v16M0 8h16" />
          </svg>
        </div>
        <div className={`absolute bottom-6 left-6 ${isLight ? "text-slate-600/70" : "text-white/30"}`} aria-hidden="true">
          <svg className="h-4 w-4" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1">
            <path d="M8 0v16M0 8h16" />
          </svg>
        </div>
        <div className={`absolute bottom-6 right-6 ${isLight ? "text-slate-600/70" : "text-white/30"}`} aria-hidden="true">
          <svg className="h-4 w-4" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1">
            <path d="M8 0v16M0 8h16" />
          </svg>
        </div>

        {/* Blueprint coordinate telemetry stamp */}
        <div className={`telemetry absolute top-5 left-14 hidden text-[9px] tracking-[0.24em] lg:block ${isLight ? "text-slate-600" : "text-zinc-500"}`}>
          ENGINEERING BLUEPRINT // GRID 128×128PX // ARCHITECTURAL HUD
        </div>
        <div className={`telemetry absolute top-5 right-14 hidden text-[9px] tracking-[0.24em] lg:block ${isLight ? "text-slate-600" : "text-zinc-500"}`}>
          SYS_01 // DETERMINISTIC VOICE RUNTIME
        </div>
      </div>

      {/* Razor-thin diagonal vector lines */}
      <div ref={linesRef} className="absolute will-change-transform" style={{ inset: "-20px", backgroundImage: HAIRLINES_BG }} />

      {/* Top-left slab stack */}
      <div
        ref={tlRef}
        className="absolute will-change-transform"
        style={{
          left: "-14px",
          top: "-14px",
          width: `calc(${SLAB_SIZE} + 14px)`,
          height: `calc(${SLAB_SIZE} + 14px)`,
          opacity: isLight ? 0.22 : 0.55,
          transition: "opacity 200ms ease",
        }}
      >
        <SlabStack />
      </div>

      {/* Bottom-right slab stack */}
      <div
        ref={brRef}
        className="absolute will-change-transform"
        style={{
          right: "-14px",
          bottom: "-14px",
          width: `calc(${SLAB_SIZE} + 14px)`,
          height: `calc(${SLAB_SIZE} + 14px)`,
          opacity: isLight ? 0.18 : 0.4,
          transition: "opacity 200ms ease",
        }}
      >
        <div className="absolute inset-0" style={{ transform: "rotate(180deg)" }}>
          <SlabStack />
        </div>
      </div>

      <div className={`telemetry absolute bottom-4 left-5 hidden items-center gap-4 md:flex ${isLight ? "text-slate-600" : "text-zinc-500"}`}>
        <span ref={coordRef}>CRSR  X 0000  Y 0000</span>
        <span
          style={{
            opacity: developerMode ? 1 : 0,
            transition: "opacity 600ms cubic-bezier(0.7, 0, 0.3, 1)",
          }}
        >
          BLUEPRINT GRID // ON
        </span>
      </div>

      <div className="film-grain-layer" />
    </div>
  );
};

export default CarbonBackdrop;
