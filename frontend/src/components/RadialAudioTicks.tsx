"use client";

import React, { memo, useEffect, useRef } from "react";
import type { SphereState } from "@/components/AcousticSphere3D";
import { useVoxeraStore } from "@/store/useVoxeraStore";

export interface RadialAudioTicksProps {
  bus: { subs: Set<(n: number) => void> };
  state: SphereState;
  className?: string;
}

const TICK_COUNT = 120;

export const RadialAudioTicks = memo(function RadialAudioTicks({
  bus,
  state,
  className = "",
}: RadialAudioTicksProps) {
  const theme = useVoxeraStore((s) => s.theme);
  const themeRef = useRef(theme);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const ampRef = useRef(0);
  const stateRef = useRef(state);

  useEffect(() => {
    themeRef.current = theme;
  }, [theme]);

  useEffect(() => {
    stateRef.current = state;
  }, [state]);

  useEffect(() => {
    const onAmp = (n: number) => {
      ampRef.current = n;
    };
    bus.subs.add(onAmp);
    return () => {
      bus.subs.delete(onAmp);
    };
  }, [bus]);

  useEffect(() => {
    const cv = canvasRef.current;
    if (!cv) return;
    const ctx = cv.getContext("2d");
    if (!ctx) return;

    let raf = 0;
    let smoothAmp = 0;

    const render = (time: number) => {
      raf = requestAnimationFrame(render);

      const targetAmp = ampRef.current;
      smoothAmp += (targetAmp - smoothAmp) * 0.18;

      const w = cv.clientWidth;
      const h = cv.clientHeight;
      if (!w || !h) return;

      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const reqW = Math.round(w * dpr);
      const reqH = Math.round(h * dpr);
      if (cv.width !== reqW || cv.height !== reqH) {
        cv.width = reqW;
        cv.height = reqH;
      }

      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);

      const cx = w / 2;
      const cy = h / 2;
      const R = Math.min(cx, cy);

      // Radial base position between inner lens well and outer bezel
      const r_base = R * 0.725;
      const tSec = time / 1000;
      const isLive = stateRef.current === "speaking" || stateRef.current === "listening";
      const isLight = themeRef.current === "light";

      // Continuous clockwise rotation (1 full revolution every 60 seconds)
      const rotAngle = (tSec * Math.PI * 2) / 60;

      // Circular hairline track
      ctx.beginPath();
      ctx.arc(cx, cy, r_base, 0, Math.PI * 2);
      ctx.lineWidth = 0.75;
      ctx.strokeStyle = isLight ? "rgba(15, 23, 42, 0.12)" : "rgba(255, 255, 255, 0.08)";
      ctx.stroke();

      // Rotating subtle outer specular accent arc (radar sweep effect)
      ctx.beginPath();
      ctx.arc(cx, cy, r_base + 8, rotAngle, rotAngle + Math.PI * 0.35);
      ctx.lineWidth = 1;
      const arcGrad = ctx.createLinearGradient(
        cx + Math.cos(rotAngle) * r_base,
        cy + Math.sin(rotAngle) * r_base,
        cx + Math.cos(rotAngle + Math.PI * 0.35) * r_base,
        cy + Math.sin(rotAngle + Math.PI * 0.35) * r_base
      );
      if (isLight) {
        arcGrad.addColorStop(0, "rgba(15, 23, 42, 0)");
        arcGrad.addColorStop(0.5, "rgba(15, 23, 42, 0.22)");
        arcGrad.addColorStop(1, "rgba(15, 23, 42, 0)");
      } else {
        arcGrad.addColorStop(0, "rgba(255, 255, 255, 0)");
        arcGrad.addColorStop(0.5, "rgba(255, 255, 255, 0.18)");
        arcGrad.addColorStop(1, "rgba(255, 255, 255, 0)");
      }
      ctx.strokeStyle = arcGrad;
      ctx.stroke();

      for (let i = 0; i < TICK_COUNT; i++) {
        // Physical angle of the tick line (rotating clockwise)
        const angleRad = (i / TICK_COUNT) * Math.PI * 2 - Math.PI / 2 + rotAngle;

        // Screen-space angle in degrees (0° at 12 o'clock, 180° at 6 o'clock)
        const screenAngleRad = ((angleRad + Math.PI / 2) % (Math.PI * 2) + Math.PI * 2) % (Math.PI * 2);
        const screenDeg = (screenAngleRad / (Math.PI * 2)) * 360;

        // Bottom dock fade: fixed around screenDeg = 180° (where Listen & Talk pills sit)
        let alphaFactor = 1.0;
        const distFromBottom = Math.abs(screenDeg - 180);
        if (distFromBottom < 38) {
          alphaFactor = 0.04 + Math.max(0, (distFromBottom - 14) / 24) * 0.16;
        } else if (distFromBottom < 54) {
          const t = (distFromBottom - 38) / 16;
          alphaFactor = 0.2 + t * 0.8;
        }

        // Top arc fade: fixed around screenDeg = 0° (where "Aanya" text sits)
        const distFromTop = screenDeg > 180 ? 360 - screenDeg : screenDeg;
        if (distFromTop < 18) {
          alphaFactor *= 0.18 + (distFromTop / 18) * 0.45;
        }

        // Base tick length hierarchy (harmonic watch peaks like reference image)
        let baseLen = 6.5;
        let isCardinal = false;
        let isMajor = false;

        if (i % 30 === 0) {
          baseLen = 14;
          isCardinal = true;
        } else if (i % 10 === 0) {
          baseLen = 10;
          isMajor = true;
        } else if (i % 5 === 0) {
          baseLen = 8;
          isMajor = true;
        }

        // Live dynamic audio audio reactivity
        let dynamicBoost = 0;
        if (isLive) {
          const wave =
            Math.sin(tSec * 6 + i * 0.35) * 0.45 +
            Math.sin(tSec * 11 + i * 0.7) * 0.3 +
            Math.sin(tSec * 2.5 - i * 0.2) * 0.25;
          dynamicBoost = smoothAmp * 16 * Math.max(0.1, wave + 0.6);
        } else {
          // Imperceptible organic breathing in idle
          const idleWave = Math.sin(tSec * 1.5 + (i / TICK_COUNT) * Math.PI * 4) * 0.75;
          dynamicBoost = idleWave;
        }

        const totalLen = Math.max(3, baseLen + dynamicBoost);

        const cosA = Math.cos(angleRad);
        const sinA = Math.sin(angleRad);
        const x1 = cx + cosA * r_base;
        const y1 = cy + sinA * r_base;
        const x2 = cx + cosA * (r_base + totalLen);
        const y2 = cy + sinA * (r_base + totalLen);

        const baseAlpha = isCardinal ? 0.68 : isMajor ? 0.44 : 0.22;
        const activeAlphaBoost = isLive ? smoothAmp * 0.52 : 0;
        const finalAlpha = Math.min(0.95, (baseAlpha + activeAlphaBoost) * alphaFactor);

        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.lineTo(x2, y2);
        ctx.lineWidth = isCardinal ? 1.5 : isMajor ? 1.15 : 0.85;
        ctx.strokeStyle = isLight
          ? `rgba(15, 23, 42, ${finalAlpha.toFixed(3)})`
          : `rgba(255, 255, 255, ${finalAlpha.toFixed(3)})`;
        ctx.stroke();
      }
    };

    raf = requestAnimationFrame(render);
    return () => {
      cancelAnimationFrame(raf);
    };
  }, []);

  return <canvas ref={canvasRef} className={`pointer-events-none absolute inset-0 h-full w-full ${className}`} aria-hidden="true" />;
});

export default RadialAudioTicks;

