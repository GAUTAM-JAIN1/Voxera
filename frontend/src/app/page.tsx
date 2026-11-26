"use client";

import React from "react";
import Navbar from "@/components/Navbar";
import { CarbonBackdrop } from "@/components/CarbonBackdrop";
import { HeroHeadline } from "@/components/HeroHeadline";
import HeroDemoStage from "@/components/HeroDemoStage";
import PromptCommandDeck from "@/components/PromptCommandDeck";
import { DomainMarquee } from "@/components/DomainMarquee";
import { LiveBuildPipeline } from "@/components/LiveBuildPipeline";
import { CombatVerificationView } from "@/components/CombatVerificationView";
import { AuthModal } from "@/components/AuthModal";
import { WorkspaceDrawer } from "@/components/WorkspaceDrawer";
import { AgentLiveSessionModal } from "@/components/AgentLiveSessionModal";
import { useVoxeraStore } from "@/store/useVoxeraStore";

export default function HomePage() {
  const mode = useVoxeraStore((s) => s.mode);
  const stage = useVoxeraStore((s) => s.stage);
  const isScanningMode = useVoxeraStore((s) => s.isScanningMode);
  const scanCount = useVoxeraStore((s) => s.scanCount);
  const scanDirection = useVoxeraStore((s) => s.scanDirection);
  const initSession = useVoxeraStore((s) => s.initSession);

  React.useEffect(() => {
    initSession();
  }, [initSession]);

  return (
    <div className="min-h-screen w-full text-[var(--text-primary)] font-sans antialiased overflow-x-hidden selection:bg-white selection:text-black relative">
      {/* Dynamic CarbonBackdrop with Developer Mode Blueprint Grid */}
      <CarbonBackdrop developerMode={mode === "developer"} />

      {/* Optical scanline sweep */}
      {isScanningMode && (
        <div
          key={scanCount}
          aria-hidden="true"
          className="optical-scanline"
          data-dir={scanDirection === "rtl" ? "rtl" : undefined}
        />
      )}

      {/* Fixed top Navbar */}
      <Navbar />

      {/* Main Content by Stage */}
      <main className="relative z-10 mx-auto max-w-7xl px-4 pb-20 pt-28 sm:px-6 sm:pt-32 lg:pt-36">
        {stage === "landing" && (
          <>
            {/* Top Centered Hero Headline */}
            <HeroHeadline />

            {/* 2-Column Split Cockpit Layout with generous professional proportions */}
            <div className="mt-16 sm:mt-20 lg:mt-24 grid grid-cols-1 lg:grid-cols-12 gap-10 lg:gap-10 xl:gap-16 items-center">
              {/* Left Column: Rotating Smoked-Glass Clock Dial Medallion */}
              <div className="lg:col-span-5 xl:col-span-5 flex flex-col items-center justify-center w-full">
                <HeroDemoStage />
              </div>

              {/* Right Column: Prompt Command Deck */}
              <div className="lg:col-span-7 xl:col-span-7 flex flex-col justify-center w-full">
                <PromptCommandDeck />
              </div>
            </div>

            {/* Full-width Domain Marquee beneath the cockpit */}
            <div className="mt-20 sm:mt-24 lg:mt-28">
              <DomainMarquee />
            </div>
          </>
        )}

        {stage === "building" && <LiveBuildPipeline />}

        {(stage === "verified" || stage === "combat") && <CombatVerificationView />}
      </main>

      {/* Global Modals & Drawers */}
      <AuthModal />
      <WorkspaceDrawer />
      <AgentLiveSessionModal />
    </div>
  );
}
