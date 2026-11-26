"use client";

import React, { useState, useEffect, useRef } from "react";
import { Loader2, Lock, Mail, User as UserIcon, X } from "lucide-react";
import { toast } from "sonner";
import { useVoxeraStore } from "@/store/useVoxeraStore";

const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

export const AuthModal: React.FC = () => {
  const theme = useVoxeraStore((s) => s.theme);
  const authModalOpen = useVoxeraStore((s) => s.authModalOpen);
  const authModalTab = useVoxeraStore((s) => s.authModalTab);
  const openAuthModal = useVoxeraStore((s) => s.openAuthModal);
  const closeAuthModal = useVoxeraStore((s) => s.closeAuthModal);
  const login = useVoxeraStore((s) => s.login);
  const signup = useVoxeraStore((s) => s.signup);

  const [tab, setTab] = useState<"login" | "signup">("login");
  const [name, setName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [errors, setErrors] = useState<{ name?: string; email?: string; password?: string }>({});
  const [isSubmitting, setIsSubmitting] = useState(false);

  const modalRef = useRef<HTMLDivElement | null>(null);

  // Sync tab with store state when opened
  useEffect(() => {
    if (authModalOpen) {
      setTab(authModalTab || "login");
      setErrors({});
    }
  }, [authModalOpen, authModalTab]);

  // Handle Escape key & pointer-down outside
  useEffect(() => {
    if (!authModalOpen) return;

    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") closeAuthModal();
    };

    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [authModalOpen, closeAuthModal]);

  if (!authModalOpen) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const newErrors: { name?: string; email?: string; password?: string } = {};

    if (tab === "signup" && !name.trim()) {
      newErrors.name = "Name is required";
    }

    if (!email.trim() || !/^\S+@\S+\.\S+$/.test(email.trim())) {
      newErrors.email = "Valid email address required";
    }

    if (!password || password.length < 6) {
      newErrors.password = "Password must be at least 6 characters";
    }

    if (Object.keys(newErrors).length > 0) {
      setErrors(newErrors);
      return;
    }

    setIsSubmitting(true);
    try {
      if (tab === "login") {
        await login(email.trim(), password);
        toast.success("Welcome back to Voxera.");
      } else {
        await signup(name.trim(), email.trim(), password);
        toast.success("Account created successfully.");
      }

      setName("");
      setEmail("");
      setPassword("");
      setErrors({});
      closeAuthModal();
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "Authentication failed";
      setErrors({ password: msg });
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      className={`fixed inset-0 z-50 flex items-center justify-center p-4 transition-opacity duration-200 ${
        theme === "light" ? "bg-slate-950/45 backdrop-blur-md" : "bg-black/75 backdrop-blur-md"
      }`}
      onClick={(e) => {
        if (modalRef.current && !modalRef.current.contains(e.target as Node)) {
          closeAuthModal();
        }
      }}
    >
      <div
        ref={modalRef}
        className="glass-panel-elevated relative w-full max-w-md p-6 sm:p-8"
        style={{ "--r": "28px" } as React.CSSProperties}
      >
        {/* Close Button */}
        <button
          type="button"
          onClick={closeAuthModal}
          aria-label="Close dialog"
          className="absolute top-5 right-5 flex h-8 w-8 items-center justify-center rounded-full text-zinc-400 hover:bg-white/10 hover:text-white transition-colors"
        >
          <X className="h-4 w-4" />
        </button>

        {/* Modal Eyebrow & Title */}
        <div className="text-center">
          <span className="telemetry text-zinc-400">VOXERA ACCOUNT // RUNTIME AUTH</span>
          <h2 className="font-display mt-2 text-2xl font-bold text-[var(--text-primary)] tracking-tight" style={DISPLAY}>
            {tab === "login" ? "Welcome back" : "Create your account"}
          </h2>
          <p className="mt-1 text-xs text-zinc-400">
            {tab === "login"
              ? "Access your saved agents, voice telemetry, and combat suites."
              : "Save verified voice agents and deploy real-time telephony pipelines."}
          </p>
        </div>

        {/* Segmented Pill Switch */}
        <div className="glass-pill mt-6 p-1 flex items-center justify-center gap-1">
          <button
            type="button"
            onClick={() => {
              setTab("login");
              openAuthModal("login");
              setErrors({});
            }}
            className={`flex-1 py-1.5 rounded-full text-xs font-medium transition-all ${
              tab === "login"
                ? theme === "light"
                  ? "bg-slate-900 text-white shadow-md font-semibold"
                  : "bg-white text-black shadow-md font-semibold"
                : theme === "light"
                ? "text-slate-600 hover:text-slate-900"
                : "text-zinc-400 hover:text-white"
            }`}
          >
            Log in
          </button>
          <button
            type="button"
            onClick={() => {
              setTab("signup");
              openAuthModal("signup");
              setErrors({});
            }}
            className={`flex-1 py-1.5 rounded-full text-xs font-medium transition-all ${
              tab === "signup"
                ? theme === "light"
                  ? "bg-slate-900 text-white shadow-md font-semibold"
                  : "bg-white text-black shadow-md font-semibold"
                : theme === "light"
                ? "text-slate-600 hover:text-slate-900"
                : "text-zinc-400 hover:text-white"
            }`}
          >
            Create account
          </button>
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} className="mt-6 space-y-4">
          {tab === "signup" && (
            <div className="space-y-1.5">
              <label className="telemetry block text-zinc-400">FULL NAME</label>
              <div className="glass-input-etched flex items-center gap-2.5 rounded-xl px-3.5 py-2.5">
                <UserIcon className="h-4 w-4 text-zinc-500 shrink-0" />
                <input
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder="Aarav Sharma"
                  className="w-full bg-transparent text-xs text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)]"
                />
              </div>
              {errors.name && <p className="text-[10px] text-red-400 font-mono" style={MONO}>{errors.name}</p>}
            </div>
          )}

          <div className="space-y-1.5">
            <label className="telemetry block text-zinc-400">EMAIL ADDRESS</label>
            <div className="glass-input-etched flex items-center gap-2.5 rounded-xl px-3.5 py-2.5">
              <Mail className="h-4 w-4 text-zinc-500 shrink-0" />
              <input
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@company.com"
                className="w-full bg-transparent text-xs text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)]"
              />
            </div>
            {errors.email && <p className="text-[10px] text-red-400 font-mono" style={MONO}>{errors.email}</p>}
          </div>

          <div className="space-y-1.5">
            <label className="telemetry block text-zinc-400">PASSWORD</label>
            <div className="glass-input-etched flex items-center gap-2.5 rounded-xl px-3.5 py-2.5">
              <Lock className="h-4 w-4 text-zinc-500 shrink-0" />
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••••••"
                className="w-full bg-transparent text-xs text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)]"
              />
            </div>
            {errors.password && <p className="text-[10px] text-red-400 font-mono" style={MONO}>{errors.password}</p>}
          </div>

          <button
            type="submit"
            disabled={isSubmitting}
            data-magnetic
            className="btn-white mt-6 w-full py-2.5 text-xs font-semibold flex items-center justify-center gap-2"
          >
            {isSubmitting && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
            <span>
              {isSubmitting
                ? "Verifying…"
                : tab === "login"
                ? "Sign In to Workspace"
                : "Create Account & Continue"}
            </span>
          </button>
        </form>
      </div>
    </div>
  );
};

export default AuthModal;

