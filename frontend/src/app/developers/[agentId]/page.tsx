import { Suspense } from "react";
import DeveloperConsole from "@/components/DeveloperConsole";

// Dynamic params are awaited inside a Suspense boundary so cacheComponents / PPR prerender stays clean.
async function ConsoleLoader({ params }: { params: Promise<{ agentId: string }> }) {
  const { agentId } = await params;
  return <DeveloperConsole key={agentId} agentId={agentId} />;
}

export default function DevelopersPage({ params }: { params: Promise<{ agentId: string }> }) {
  return (
    <Suspense
      fallback={
        <div className="grid min-h-screen place-items-center">
          <span className="telemetry">Loading developer console</span>
        </div>
      }
    >
      <ConsoleLoader params={params} />
    </Suspense>
  );
}
