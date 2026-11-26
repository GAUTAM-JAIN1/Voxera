"use client";

import React, { useEffect, useRef } from "react";

export type SphereState = "idle" | "connecting" | "listening" | "thinking" | "speaking";

export interface AcousticSphere3DProps {
  state: SphereState;
  amplitude?: number; // 0..1
  size?: number; // CSS px, default 280
  interactiveTilt?: boolean;
  className?: string;
}

const POINT_COUNT = 320;
const RING_SEGMENTS = 120;
const TAU = Math.PI * 2;
const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5));
const STATES: SphereState[] = ["idle", "connecting", "listening", "thinking", "speaking"];

/* Faster than before (~4x idle) */
const SPIN_SPEED: Record<SphereState, number> = {
  idle: 0.7,
  connecting: 1.9,
  listening: 0.55,
  thinking: 2.3,
  speaking: 1.25,
};
const RING_SPEED: Record<SphereState, number> = {
  idle: 0.9,
  connecting: 2.4,
  listening: 1.0,
  thinking: 3.4,
  speaking: 1.8,
};

const WHITE = "#FAFAFA";
const SILVER = "#C8CCD4";
const GRAPHITE = "#7C818C";

// Light from top-left-front (z negative = toward viewer)
const L_LEN = Math.hypot(-0.5, -0.6, -0.62);
const LX = -0.5 / L_LEN;
const LY = -0.6 / L_LEN;
const LZ = -0.62 / L_LEN;

const RINGS = [
  { r: 1.3, tiltX: 1.15, tiltZ: 0.3, harm: 5, dir: 1, off: 0 },
  { r: 1.14, tiltX: -0.55, tiltZ: -0.8, harm: 3, dir: -1, off: 1.7 },
];

/** Pure math, SSR-safe: Fibonacci sphere point cloud. */
function buildSphere() {
  const bx = new Float32Array(POINT_COUNT);
  const by = new Float32Array(POINT_COUNT);
  const bz = new Float32Array(POINT_COUNT);
  const lon = new Float32Array(POINT_COUNT);
  const seed = new Float32Array(POINT_COUNT);
  for (let i = 0; i < POINT_COUNT; i++) {
    const y = 1 - (2 * (i + 0.5)) / POINT_COUNT;
    const r = Math.sqrt(Math.max(0, 1 - y * y));
    const theta = i * GOLDEN_ANGLE;
    bx[i] = Math.cos(theta) * r;
    by[i] = y;
    bz[i] = Math.sin(theta) * r;
    lon[i] = Math.atan2(bz[i], bx[i]);
    const s = Math.sin(i * 12.9898) * 43758.5453;
    seed[i] = (s - Math.floor(s)) * TAU;
  }
  return { bx, by, bz, lon, seed };
}
const SPHERE = buildSphere();

const clamp = (v: number, lo: number, hi: number) => (v < lo ? lo : v > hi ? hi : v);

export const AcousticSphere3D: React.FC<AcousticSphere3DProps> = ({
  state,
  amplitude = 0,
  size = 280,
  interactiveTilt = true,
  className = "",
}) => {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const stateRef = useRef<SphereState>(state);
  const ampRef = useRef<number>(amplitude);
  const hoverRef = useRef(false);
  const tiltTarget = useRef({ x: 0, y: 0 });

  useEffect(() => {
    stateRef.current = state;
  }, [state]);

  useEffect(() => {
    ampRef.current = amplitude;
  }, [amplitude]);

  // Pointer tilt
  useEffect(() => {
    if (!interactiveTilt) {
      tiltTarget.current.x = 0;
      tiltTarget.current.y = 0;
      return;
    }
    const onMove = (e: PointerEvent) => {
      const el = wrapRef.current;
      if (!el) return;
      const rect = el.getBoundingClientRect();
      const mx = rect.left + rect.width / 2;
      const my = rect.top + rect.height / 2;
      tiltTarget.current.x = clamp((e.clientX - mx) / (window.innerWidth * 0.5), -1, 1);
      tiltTarget.current.y = clamp((e.clientY - my) / (window.innerHeight * 0.5), -1, 1);
    };
    const onLeave = () => {
      tiltTarget.current.x = 0;
      tiltTarget.current.y = 0;
    };
    window.addEventListener("pointermove", onMove, { passive: true });
    document.documentElement.addEventListener("mouseleave", onLeave);
    return () => {
      window.removeEventListener("pointermove", onMove);
      document.documentElement.removeEventListener("mouseleave", onLeave);
    };
  }, [interactiveTilt]);

  // Render loop
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const motion = reduce ? 0.35 : 1;
    const sizeScale = size / 280;

    let dpr = 1;
    const resize = () => {
      dpr = Math.min(window.devicePixelRatio || 1, 3);
      canvas.width = Math.round(size * dpr);
      canvas.height = Math.round(size * dpr);
    };
    resize();

    const { bx, by, bz, lon, seed } = SPHERE;
    const px = new Float32Array(POINT_COUNT);
    const py = new Float32Array(POINT_COUNT);
    const pz = new Float32Array(POINT_COUNT);
    const ps = new Float32Array(POINT_COUNT);
    const pf = new Float32Array(POINT_COUNT);
    const pspec = new Float32Array(POINT_COUNT);
    const rX = new Float32Array(RING_SEGMENTS + 1);
    const rY = new Float32Array(RING_SEGMENTS + 1);
    const rZ = new Float32Array(RING_SEGMENTS + 1);

    const w: Record<SphereState, number> = {
      idle: 1,
      connecting: 0,
      listening: 0,
      thinking: 0,
      speaking: 0,
    };
    let amp = 0;
    let wHov = 0;
    let rotY = 0.6;
    let ringPhase = 0;
    let t = 0;
    let tiltX = 0;
    let tiltY = 0;
    let last = performance.now();
    let raf = 0;

    const cx = size / 2;
    const cy = size / 2;
    const unit = size * 0.29;

    const frame = (now: number) => {
      raf = requestAnimationFrame(frame);

      const dt = Math.min(0.05, Math.max(0, (now - last) / 1000));
      last = now;
      t += dt * motion * 1.25;

      const curDpr = Math.min(window.devicePixelRatio || 1, 3);
      if (curDpr !== dpr) resize();

      // ── Smoothed parameters ──
      const kA = 1 - Math.exp(-dt * 9);
      amp += (clamp(ampRef.current, 0, 1) - amp) * kA;

      const kW = 1 - Math.exp(-dt * 5);
      const curState = stateRef.current;
      let spin = 0;
      let rspin = 0;
      for (const s of STATES) {
        w[s] += ((s === curState ? 1 : 0) - w[s]) * kW;
        spin += w[s] * SPIN_SPEED[s];
        rspin += w[s] * RING_SPEED[s];
      }
      const wI = w.idle;
      const wC = w.connecting;
      const wL = w.listening;
      const wT = w.thinking;
      const wS = w.speaking;

      wHov += ((hoverRef.current ? 1 : 0) - wHov) * (1 - Math.exp(-dt * 6));

      const kT = 1 - Math.exp(-dt * 4);
      tiltX += (tiltTarget.current.x - tiltX) * kT;
      tiltY += (tiltTarget.current.y - tiltY) * kT;

      rotY += (spin + wHov * 1.4) * dt * motion;
      ringPhase += (rspin + wHov * 1.5) * dt * motion;

      const yaw = rotY + tiltX * 0.8;
      const pitch = 0.36 + Math.sin(t * 0.21) * 0.07 + tiltY * 0.45;
      const cY = Math.cos(yaw);
      const sY = Math.sin(yaw);
      const cX = Math.cos(pitch);
      const sX = Math.sin(pitch);

      const breathe = Math.sin(t * 0.9) * 0.012;
      const flare = clamp(wS * amp * 1.2 + wT * 0.12 + wHov * 0.18, 0, 1);

      // ── Project the point cloud ──
      for (let i = 0; i < POINT_COUNT; i++) {
        const x = bx[i];
        const y = by[i];
        const z = bz[i];

        const x1 = x * cY + z * sY;
        const z1 = -x * sY + z * cY;
        const y2 = y * cX - z1 * sX;
        const z2 = y * sX + z1 * cX;

        const sd = seed[i];
        const dIdle = breathe + Math.sin(t * 0.6 + sd * 2) * 0.006;
        const dConn = 0.06 * Math.sin(t * 6 - (y + 1) * 4) - 0.02;
        const dList = -(0.045 + amp * 0.12) * (0.5 + 0.5 * Math.sin(t * 5.2 + Math.abs(y) * 5.5));
        const dThink = -0.07 + Math.sin(t * 3 + sd * 3) * 0.012;
        const dSpeak =
          amp * 0.24 * Math.sin(y * 5.2 + t * 4.4 + sd) * Math.cos(lon[i] * 3 - t * 2.6) +
          amp * 0.05 * Math.sin(t * 14 + sd * 6);
        const dHov = 0.05 * Math.sin(t * 6 + sd * 2 + y * 3);
        const k = 1 + wI * dIdle + wC * dConn + wL * dList + wT * dThink + wS * dSpeak + wHov * dHov;

        const X = x1 * k;
        const Y = y2 * k;
        const Z = z2 * k;
        const s = 4 / (4 + Z);

        px[i] = cx + X * unit * s;
        py[i] = cy + Y * unit * s;
        pz[i] = Z;
        ps[i] = s;
        pf[i] = clamp((1 - z2) * 0.5, 0, 1);
        pspec[i] = Math.pow(Math.max(0, x1 * LX + y2 * LY + z2 * LZ), 10);
      }

      // ── Draw ──
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, size, size);
      ctx.globalCompositeOperation = "source-over";

      const halo = ctx.createRadialGradient(cx, cy, unit * 0.3, cx, cy, size * 0.5);
      halo.addColorStop(0, `rgba(200,204,212,${0.05 + amp * 0.08 * (wS + wL) + wHov * 0.05})`);
      halo.addColorStop(1, "rgba(200,204,212,0)");
      ctx.globalAlpha = 1;
      ctx.fillStyle = halo;
      ctx.fillRect(0, 0, size, size);

      const drawPoints = (back: boolean) => {
        for (let i = 0; i < POINT_COUNT; i++) {
          if ((pz[i] >= 0) !== back) continue;
          const f = pf[i];
          const sp = pspec[i];
          const alpha = clamp(
            (0.18 + 0.72 * f) * (0.75 + 0.5 * amp * (wS + wL)) + sp * 0.5 * (0.4 + flare) + wHov * 0.14,
            0.05,
            1
          );
          const radius =
            (0.55 + 1.25 * f + sp * 1.4 * (0.5 + flare) + wHov * 0.35) * ps[i] * sizeScale * (1 - wT * 0.2);
          ctx.globalAlpha = alpha;
          ctx.fillStyle = f > 0.55 || sp > 0.35 ? WHITE : f > 0.3 ? SILVER : GRAPHITE;
          ctx.beginPath();
          ctx.arc(px[i], py[i], radius, 0, TAU);
          ctx.fill();
        }
      };

      drawPoints(true);

      const bodyDisp =
        wI * breathe + wL * -(0.04 + amp * 0.06) + wT * -0.07 + wS * amp * 0.05 + wC * 0.01 + wHov * 0.02;
      const bodyR = unit * (1 + bodyDisp) * 1.02;
      const body = ctx.createRadialGradient(cx - bodyR * 0.36, cy - bodyR * 0.4, bodyR * 0.05, cx, cy, bodyR * 1.02);
      body.addColorStop(0, "rgba(214,218,225,0.22)");
      body.addColorStop(0.35, "rgba(80,84,94,0.16)");
      body.addColorStop(0.72, "rgba(20,21,25,0.3)");
      body.addColorStop(0.93, "rgba(200,204,212,0.12)");
      body.addColorStop(1, "rgba(200,204,212,0)");
      ctx.globalAlpha = 1;
      ctx.fillStyle = body;
      ctx.beginPath();
      ctx.arc(cx, cy, bodyR * 1.02, 0, TAU);
      ctx.fill();

      drawPoints(false);

      // Tilted harmonic rings
      const ringGain = 0.7 + 0.5 * amp * (wS + wL) + 0.25 * wT + 0.35 * wHov;
      for (let ri = 0; ri < RINGS.length; ri++) {
        const ring = RINGS[ri];
        const tA = ring.tiltX + Math.sin(t * 0.3 * ring.dir + ring.off) * 0.14;
        const tB = ring.tiltZ + t * 0.05 * ring.dir * (1 + 2 * wT);
        const cA = Math.cos(tA);
        const sA = Math.sin(tA);
        const cB = Math.cos(tB);
        const sB = Math.sin(tB);

        const baseR =
          ring.r * (1 - 0.1 * wT - wL * (0.05 + 0.05 * amp)) * (1 + wC * 0.04 * Math.sin(t * 6)) * (1 + wHov * 0.03);
        const hAmp = 0.01 + wS * amp * 0.1 + wL * amp * 0.03 + wT * 0.018 + wHov * 0.02;

        for (let j = 0; j <= RING_SEGMENTS; j++) {
          const phi = (j / RING_SEGMENTS) * TAU;
          const rr =
            baseR *
            (1 +
              hAmp * Math.sin(phi * ring.harm + ringPhase * ring.dir + ring.off) +
              hAmp * 0.5 * Math.cos(phi * (ring.harm + 2) - ringPhase * 1.7));
          const lx = Math.cos(phi) * rr;
          const lz = Math.sin(phi) * rr;

          const ty1 = -lz * sA;
          const tz1 = lz * cA;
          const tx2 = lx * cB - ty1 * sB;
          const ty2 = lx * sB + ty1 * cB;

          const gx = tx2 * cY + tz1 * sY;
          const gz1 = -tx2 * sY + tz1 * cY;
          const gy = ty2 * cX - gz1 * sX;
          const gz = ty2 * sX + gz1 * cX;
          const s = 4 / (4 + gz);

          rX[j] = cx + gx * unit * s;
          rY[j] = cy + gy * unit * s;
          rZ[j] = gz;
        }

        for (let j = 0; j < RING_SEGMENTS; j++) {
          const zAvg = (rZ[j] + rZ[j + 1]) * 0.5;
          const f = clamp((1 - zAvg / 1.4) * 0.5, 0, 1);
          ctx.globalAlpha = clamp((0.1 + 0.6 * f) * ringGain, 0.03, 1);
          ctx.strokeStyle = f > 0.5 ? WHITE : SILVER;
          ctx.lineWidth = (0.6 + 0.8 * f) * Math.max(0.7, sizeScale);
          ctx.beginPath();
          ctx.moveTo(rX[j], rY[j]);
          ctx.lineTo(rX[j + 1], rY[j + 1]);
          ctx.stroke();
        }
      }

      // Specular glints
      if (flare > 0.3) {
        ctx.globalAlpha = clamp(flare * 0.8, 0, 1);
        ctx.strokeStyle = WHITE;
        ctx.lineWidth = 0.8;
        ctx.beginPath();
        for (let i = 0; i < POINT_COUNT; i++) {
          if (pspec[i] > 0.8 && pz[i] < 0) {
            const g = (2 + 8 * flare) * ps[i] * sizeScale;
            ctx.moveTo(px[i] - g, py[i]);
            ctx.lineTo(px[i] + g, py[i]);
            ctx.moveTo(px[i], py[i] - g);
            ctx.lineTo(px[i], py[i] + g);
          }
        }
        ctx.stroke();
      }

      // Central specular core
      const coreR = unit * (0.14 + amp * 0.1 * wS + 0.02 * Math.sin(t * 2) + wHov * 0.04);
      const core = ctx.createRadialGradient(cx - coreR * 0.25, cy - coreR * 0.3, 0, cx, cy, coreR);
      core.addColorStop(0, "rgba(255,255,255,0.95)");
      core.addColorStop(0.45, "rgba(200,204,212,0.35)");
      core.addColorStop(1, "rgba(200,204,212,0)");
      ctx.globalAlpha = 1;
      ctx.fillStyle = core;
      ctx.beginPath();
      ctx.arc(cx, cy, coreR, 0, TAU);
      ctx.fill();

      // Anamorphic streak
      if (flare > 0.05) {
        const L = unit * (1.2 + amp * 1.6);
        const streak = ctx.createLinearGradient(cx - L, cy, cx + L, cy);
        streak.addColorStop(0, "rgba(250,250,250,0)");
        streak.addColorStop(0.5, `rgba(250,250,250,${0.55 * flare})`);
        streak.addColorStop(1, "rgba(250,250,250,0)");
        ctx.globalCompositeOperation = "lighter";
        ctx.globalAlpha = 1;
        ctx.fillStyle = streak;
        ctx.fillRect(cx - L, cy - 0.6, L * 2, 1.2);
        ctx.globalCompositeOperation = "source-over";
      }

      ctx.globalAlpha = 1;
    };

    raf = requestAnimationFrame(frame);

    return () => {
      cancelAnimationFrame(raf);
    };
  }, [size]);

  return (
    <div
      ref={wrapRef}
      role="img"
      aria-label={`Acoustic sphere, ${state}`}
      className={`vx-float relative select-none ${className}`}
      style={{ width: size, height: size }}
      onPointerEnter={() => {
        hoverRef.current = true;
      }}
      onPointerLeave={() => {
        hoverRef.current = false;
      }}
    >
      <div className="vx-sphere-hover" style={{ width: size, height: size }}>
        <canvas ref={canvasRef} style={{ width: size, height: size, display: "block" }} />
      </div>
    </div>
  );
};

export default AcousticSphere3D;
