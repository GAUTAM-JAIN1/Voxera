"use client";

import React, { useEffect, useRef, useState } from "react";
import { ChevronDown, LayoutGrid, LogOut, Moon, Sun } from "lucide-react";
import { useVoxeraStore, type Mode } from "@/store/useVoxeraStore";

const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

const initialsOf = (name: string) =>
  name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((w) => w[0])
    .join("")
    .toUpperCase() || "V";

const MODES: Array<{ id: Mode; label: string }> = [
  { id: "user", label: "User" },
  { id: "developer", label: "Developer" },
];

export const Navbar: React.FC = () => {
  const hydrate = useVoxeraStore((s) => s.hydrate);
  const hydrated = useVoxeraStore((s) => s.hydrated);
  const mode = useVoxeraStore((s) => s.mode);
  const setMode = useVoxeraStore((s) => s.setMode);
  const theme = useVoxeraStore((s) => s.theme);
  const toggleTheme = useVoxeraStore((s) => s.toggleTheme);
  const isScanningMode = useVoxeraStore((s) => s.isScanningMode);
  const scanCount = useVoxeraStore((s) => s.scanCount);
  const scanDirection = useVoxeraStore((s) => s.scanDirection);
  const resetToLanding = useVoxeraStore((s) => s.resetToLanding);
  const currentUser = useVoxeraStore((s) => s.currentUser);
  const agentCount = useVoxeraStore((s) => s.workspaceAgents.length);
  const openAuthModal = useVoxeraStore((s) => s.openAuthModal);
  const openWorkspace = useVoxeraStore((s) => s.openWorkspace);
  const logout = useVoxeraStore((s) => s.logout);

  const [menuOpen, setMenuOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    hydrate();
  }, [hydrate]);

  useEffect(() => {
    if (!menuOpen) return;
    const onDown = (e: PointerEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) setMenuOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenuOpen(false);
    };
    window.addEventListener("pointerdown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("pointerdown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  useEffect(() => {
    if (!currentUser) setMenuOpen(false);
  }, [currentUser]);

  return (
    <>
      {isScanningMode && (
        <div
          key={scanCount}
          aria-hidden="true"
          className="optical-scanline"
          data-dir={scanDirection === "rtl" ? "rtl" : undefined}
        />
      )}

      <header className="vx-nav-in fixed inset-x-0 top-0 z-40 px-3 pt-3 sm:px-6">
        <div className="relative mx-auto max-w-5xl" ref={menuRef}>
          <div className="glass-nav flex h-12 items-center justify-between gap-3 pl-5 pr-1.5">
            {/* Wordmark */}
            <button
              type="button"
              onClick={resetToLanding}
              aria-label="Voxera home"
              className="group flex items-center gap-2.5 rounded-full outline-none focus-visible:ring-2 focus-visible:ring-white/40"
            >
              <span
                className="vx-wordmark font-display text-[15px] font-bold tracking-[0.18em] text-[#FAFAFA]"
                style={DISPLAY}
              >
                VOXERA
              </span>
              <span aria-hidden="true" className="relative block h-5 w-5">
                <span
                  className="absolute left-1/2 top-0 h-full w-px origin-center rotate-45"
                  style={{ background: "linear-gradient(180deg, transparent, #C8CCD4 50%, transparent)" }}
                />
                <span
                  className="absolute left-[calc(50%+5px)] top-1 h-[70%] w-px origin-center rotate-45"
                  style={{ background: "linear-gradient(180deg, transparent, rgba(200,204,212,0.4) 50%, transparent)" }}
                />
              </span>
            </button>

            <div className="flex items-center gap-2 sm:gap-3">
              {/* User | Developer */}
              <div
                role="radiogroup"
                aria-label="Interface mode"
                className={`relative grid grid-cols-2 rounded-full p-0.5 ${
                  theme === "light"
                    ? "bg-slate-200/80 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.08)]"
                    : "bg-black/40 shadow-[inset_0_0_0_1px_rgba(255,255,255,0.09)]"
                }`}
              >
                <span
                  aria-hidden="true"
                  className={`absolute inset-y-0.5 left-0.5 w-[calc(50%-2px)] rounded-full ${
                    theme === "light"
                      ? "bg-slate-900 shadow-[0_2px_8px_rgba(15,23,42,0.2)]"
                      : "bg-[#FAFAFA] shadow-[0_4px_14px_-4px_rgba(255,255,255,0.5)]"
                  }`}
                  style={{
                    transform: mode === "developer" ? "translateX(100%)" : "translateX(0)",
                    transition: "transform 420ms cubic-bezier(0.34, 1.4, 0.64, 1)",
                  }}
                />
                {MODES.map((m) => {
                  const active = mode === m.id;
                  return (
                    <button
                      key={m.id}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      onClick={() => setMode(m.id)}
                      className={`hover-glow relative z-10 rounded-full px-3 py-1.5 text-[11px] font-medium tracking-wide outline-none transition-colors duration-300 sm:px-4 ${
                        active
                          ? theme === "light"
                            ? "text-white"
                            : "text-[#060608]"
                          : theme === "light"
                          ? "text-slate-600 hover:text-slate-900"
                          : "text-zinc-400 hover:text-zinc-100"
                      }`}
                    >
                      {m.label}
                    </button>
                  );
                })}
              </div>

              {/* Theme Toggle (Sun/Moon) */}
              <button
                type="button"
                onClick={toggleTheme}
                title={theme === "dark" ? "Switch to Light Mode" : "Switch to Dark Mode"}
                aria-label={theme === "dark" ? "Switch to Light Mode" : "Switch to Dark Mode"}
                className={`hover-glow flex h-9 w-9 shrink-0 items-center justify-center rounded-full outline-none transition-colors focus-visible:ring-2 ${
                  theme === "light"
                    ? "bg-slate-200/70 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.12)] hover:bg-slate-200 focus-visible:ring-slate-900/40"
                    : "bg-white/[0.06] shadow-[inset_0_0_0_1px_rgba(255,255,255,0.12)] hover:bg-white/[0.12] focus-visible:ring-white/40"
                }`}
              >
                {theme === "dark" ? (
                  <Sun className="h-4 w-4 text-zinc-300 transition-transform duration-300 hover:rotate-45" />
                ) : (
                  <Moon className="h-4 w-4 text-slate-800 transition-transform duration-300" />
                )}
              </button>

              {/* Auth slot */}
              {!hydrated ? (
                <div aria-hidden="true" className="h-9 w-[150px] rounded-full bg-white/[0.04]" />
              ) : currentUser ? (
                <button
                  type="button"
                  onClick={() => setMenuOpen((o) => !o)}
                  aria-haspopup="menu"
                  aria-expanded={menuOpen}
                  className="hover-glow flex h-9 items-center gap-2 rounded-full bg-white/[0.06] py-1 pl-1 pr-3 shadow-[inset_0_0_0_1px_rgba(200,204,212,0.2)] outline-none transition-colors hover:bg-white/[0.1] focus-visible:ring-2 focus-visible:ring-white/40"
                >
                  <span
                    className="flex h-7 w-7 items-center justify-center rounded-full bg-gradient-to-br from-[#E4E7EC] to-[#6a6f79] text-[10px] font-bold text-[#060608]"
                    style={MONO}
                  >
                    {initialsOf(currentUser.name)}
                  </span>
                  <span className="hidden max-w-[110px] truncate text-xs font-medium text-zinc-100 sm:block">
                    {currentUser.name}
                  </span>
                  <span className="text-[9px] tracking-[0.16em] text-zinc-500" style={MONO}>
                    {agentCount} {agentCount === 1 ? "AGENT" : "AGENTS"}
                  </span>
                  <ChevronDown
                    className="h-3 w-3 text-zinc-500 transition-transform duration-300"
                    style={{ transform: menuOpen ? "rotate(180deg)" : "none" }}
                  />
                </button>
              ) : (
                <div className="flex items-center gap-1 sm:gap-1.5">
                  <button
                    type="button"
                    onClick={() => openAuthModal("login")}
                    className="link-hover rounded-full px-3 py-2 text-xs font-medium text-zinc-400 outline-none transition-colors hover:text-white focus-visible:ring-2 focus-visible:ring-white/40 sm:px-3.5"
                  >
                    Log in
                  </button>
                  <button type="button" data-magnetic onClick={() => openAuthModal("signup")} className="btn-white h-9 px-4 text-xs">
                    Sign up
                  </button>
                </div>
              )}
            </div>
          </div>

          {/* Profile menu */}
          {currentUser && menuOpen && (
            <div className="absolute right-0 top-[calc(100%+8px)] w-60" role="menu">
              <div className="glass-panel p-1.5" style={{ "--r": "20px" } as React.CSSProperties}>
                <div className="px-3 pb-2 pt-2.5">
                  <div className="truncate text-xs font-medium text-zinc-100">{currentUser.name}</div>
                  <div className="truncate text-[11px] text-zinc-500">{currentUser.email}</div>
                </div>
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setMenuOpen(false);
                    openWorkspace();
                  }}
                  className="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs text-zinc-200 outline-none transition-colors hover:bg-white/[0.08] focus-visible:bg-white/[0.08]"
                >
                  <LayoutGrid className="h-3.5 w-3.5 text-zinc-400" />
                  My Workspace
                </button>
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => {
                    setMenuOpen(false);
                    logout();
                  }}
                  className="flex w-full items-center gap-2.5 rounded-xl px-3 py-2 text-left text-xs text-zinc-200 outline-none transition-colors hover:bg-white/[0.08] focus-visible:bg-white/[0.08]"
                >
                  <LogOut className="h-3.5 w-3.5 text-zinc-400" />
                  Log out
                </button>
              </div>
            </div>
          )}
        </div>
      </header>
    </>
  );
};

export default Navbar;
