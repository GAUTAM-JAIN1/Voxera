import React, { Suspense } from "react";
import type { Metadata } from "next";
import { OwnerOpsDashboard } from "@/components/OwnerOpsDashboard";

export const metadata: Metadata = {
  title: "Live Ops · Voxera",
};

type OpsPageProps = {
  params: Promise<{ agentId: string }>;
};

async function OpsDashboardContent({ params }: OpsPageProps) {
  const { agentId } = await params;
  return <OwnerOpsDashboard key={agentId} agentId={agentId} />;
}

/**
 * Route: /ops/[agentId]
 * Server Component with Suspense boundary for Next.js 16 Partial Prerendering (PPR).
 * `key` resets all client state when the owner navigates between agents.
 */
export default function OwnerOpsPage({ params }: OpsPageProps) {
  return (
    <Suspense
      fallback={
        <div className="mx-auto flex min-h-[60vh] w-full max-w-md items-center justify-center px-4">
          <div
            className="glass-panel flex items-center gap-3 p-6 text-sm"
            style={{ "--r": "20px", color: "var(--text-muted)" } as React.CSSProperties}
          >
            Loading ops overview…
          </div>
        </div>
      }
    >
      <OpsDashboardContent params={params} />
    </Suspense>
  );
}
