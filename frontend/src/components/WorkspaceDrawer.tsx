"use client";

import React, { useEffect, useRef } from "react";
import { ArrowRight, CheckCircle2, LogOut, Phone, Shield, Trash2, X } from "lucide-react";
import { toast } from "sonner";
import { useVoxeraStore, type WorkspaceAgent } from "@/store/useVoxeraStore";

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

export const WorkspaceDrawer: React.FC = () => {
  const theme = useVoxeraStore((s) => s.theme);
  const workspaceOpen = useVoxeraStore((s) => s.workspaceOpen);
  const setWorkspaceOpen = useVoxeraStore((s) => s.setWorkspaceOpen);
  const currentUser = useVoxeraStore((s) => s.currentUser);
  const logout = useVoxeraStore((s) => s.logout);
  const workspaceAgents = useVoxeraStore((s) => s.workspaceAgents);
  const deleteWorkspaceAgent = useVoxeraStore((s) => s.deleteWorkspaceAgent);
  const setActiveLiveAgent = useVoxeraStore((s) => s.setActiveLiveAgent);
  const inspectSavedAgentCombat = useVoxeraStore((s) => s.inspectSavedAgentCombat);
  const resetToLanding = useVoxeraStore((s) => s.resetToLanding);

  const drawerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!workspaceOpen) return;

    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setWorkspaceOpen(false);
    };

    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [workspaceOpen, setWorkspaceOpen]);

  if (!workspaceOpen) return null;

  const handleTalk = (agent: WorkspaceAgent) => {
    setActiveLiveAgent(agent);
  };

  const handleInspectTests = (agent: WorkspaceAgent) => {
    inspectSavedAgentCombat(agent);
  };

  const handleDelete = async (agent: WorkspaceAgent) => {
    await deleteWorkspaceAgent(agent.id);
  };

  const handleLogout = () => {
    logout();
    toast.success("Signed out successfully.");
  };

  const handleBuildFirst = () => {
    setWorkspaceOpen(false);
    resetToLanding();
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      className={`fixed inset-0 z-50 flex justify-end transition-opacity ${
        theme === "light" ? "bg-slate-950/40 backdrop-blur-sm" : "bg-black/65 backdrop-blur-sm"
      }`}
      onClick={(e) => {
        if (drawerRef.current && !drawerRef.current.contains(e.target as Node)) {
          setWorkspaceOpen(false);
        }
      }}
    >
      <div
        ref={drawerRef}
        className="glass-panel-elevated relative flex h-full w-full max-w-md flex-col justify-between overflow-y-auto border-l border-white/10 p-6 sm:p-7"
        style={{
          "--r": "0px",
          borderTopLeftRadius: "28px",
          borderBottomLeftRadius: "28px",
        } as React.CSSProperties}
      >
        {/* Top Header Row */}
        <div>
          <div className="flex items-center justify-between border-b border-white/[0.08] pb-5">
            <div className="flex items-center gap-3">
              <div className="flex h-10 w-10 items-center justify-center rounded-full bg-white/[0.08] border border-white/20 text-xs font-bold text-white shadow-inner">
                {currentUser ? initialsOf(currentUser.name) : "V"}
              </div>
              <div className="flex flex-col">
                <span className="text-xs font-semibold text-[var(--text-primary)]">
                  {currentUser?.name || "Guest Developer"}
                </span>
                <span className="text-[11px] text-zinc-400 truncate max-w-[180px]">
                  {currentUser?.email || "Local workspace storage"}
                </span>
              </div>
            </div>

            <div className="flex items-center gap-2">
              {currentUser && (
                <button
                  type="button"
                  onClick={handleLogout}
                  title="Sign out"
                  className="flex h-8 w-8 items-center justify-center rounded-full text-zinc-400 hover:bg-white/10 hover:text-white transition-colors"
                >
                  <LogOut className="h-3.5 w-3.5" />
                </button>
              )}
              <button
                type="button"
                onClick={() => setWorkspaceOpen(false)}
                title="Close drawer"
                className="flex h-8 w-8 items-center justify-center rounded-full text-zinc-400 hover:bg-white/10 hover:text-white transition-colors"
              >
                <X className="h-4 w-4" />
              </button>
            </div>
          </div>

          {/* Section: My Verified Agents */}
          <div className="mt-6 flex items-center justify-between">
            <span className="telemetry text-zinc-400">
              MY VERIFIED AGENTS // 0{workspaceAgents.length}
            </span>
            <span className="telemetry text-emerald-400">12/12 HARD PASS</span>
          </div>

          {/* Agents List */}
          <div className="mt-4 space-y-3.5">
            {workspaceAgents.length === 0 ? (
              <div className="glass-recessed rounded-2xl p-6 text-center border border-white/[0.06] mt-6">
                <Shield className="mx-auto h-8 w-8 text-zinc-600 mb-2" />
                <h4 className="text-sm font-semibold text-[var(--text-primary)]">No voice agents saved yet</h4>
                <p className="mt-1 text-xs text-zinc-400">
                  Build and adversarial-verify your first agent on the prompt deck.
                </p>
                <button
                  type="button"
                  onClick={handleBuildFirst}
                  className="btn-white mt-4 py-2 px-4 text-xs font-medium"
                >
                  Build Your First Agent
                </button>
              </div>
            ) : (
              workspaceAgents.map((agent, i) => (
                <div
                  key={agent.id}
                  className="glass-panel relative overflow-hidden rounded-2xl p-4 border border-white/[0.08] transition-all hover:border-white/20"
                  style={{ "--r": "20px" } as React.CSSProperties}
                >
                  {/* Subtle 45-degree diagonal brushed-silver corner stripe accent */}
                  <div
                    aria-hidden="true"
                    className="pointer-events-none absolute top-0 right-0 h-10 w-10 overflow-hidden"
                  >
                    <div
                      className="absolute top-0 right-0 h-14 w-3 origin-top-right rotate-45 bg-gradient-to-b from-white/30 via-white/10 to-transparent"
                    />
                  </div>

                  {/* Header Row */}
                  <div className="flex items-start justify-between gap-3 pr-4">
                    <div>
                      <span className="telemetry block text-zinc-500" style={MONO}>
                        AGENT // 0{i + 1} · {agent.id.toUpperCase().slice(0, 16)}
                      </span>
                      <h4 className="font-display mt-1 text-base font-bold text-[var(--text-primary)]" style={DISPLAY}>
                        {agent.name}
                      </h4>
                      <p className="text-xs text-zinc-400 truncate max-w-[240px] mt-0.5">
                        {agent.domain}
                      </p>
                    </div>

                    <div className="flex items-center gap-1 rounded-full bg-emerald-500/10 px-2.5 py-0.5 text-[10px] font-semibold text-emerald-300 border border-emerald-500/20">
                      <CheckCircle2 className="h-2.5 w-2.5" />
                      12/12 Verified
                    </div>
                  </div>

                  {/* Tags */}
                  <div className="mt-3 flex flex-wrap items-center gap-1.5">
                    <span className="glass-pill px-2.5 py-0.5 text-[9px] font-mono uppercase text-zinc-300" style={MONO}>
                      {agent.tone}
                    </span>
                    <span className="glass-pill px-2.5 py-0.5 text-[9px] font-mono uppercase text-zinc-300" style={MONO}>
                      {agent.language}
                    </span>
                    <span className="text-[10px] text-zinc-500 ml-1" style={MONO}>
                      {agent.createdAt}
                    </span>
                  </div>

                  {/* Actions Row */}
                  <div className="mt-4 flex items-center justify-between border-t border-white/[0.06] pt-3">
                    <div className="flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => handleTalk(agent)}
                        className="btn-white h-7 gap-1.5 px-3 text-[11px] font-semibold"
                      >
                        <Phone className="h-3 w-3 fill-current" />
                        <span>Talk</span>
                      </button>

                      <button
                        type="button"
                        onClick={() => handleInspectTests(agent)}
                        className="btn-glass h-7 gap-1.5 px-3 text-[11px]"
                      >
                        <span>Tests</span>
                        <ArrowRight className="h-2.5 w-2.5" />
                      </button>
                    </div>

                    <button
                      type="button"
                      onClick={() => handleDelete(agent)}
                      title="Delete agent"
                      className="flex h-7 w-7 items-center justify-center rounded-full text-zinc-500 hover:bg-red-500/10 hover:text-red-400 transition-colors"
                    >
                      <Trash2 className="h-3 w-3" />
                    </button>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>

        {/* Bottom Drawer Footer */}
        <div className="border-t border-white/[0.08] pt-4 mt-6">
          <div className="flex items-center justify-between text-[10px] text-zinc-500" style={MONO}>
            <span>VOXERA DETERMINISTIC RUNTIME</span>
            <span>SECURE VAULT</span>
          </div>
        </div>
      </div>
    </div>
  );
};

export default WorkspaceDrawer;

