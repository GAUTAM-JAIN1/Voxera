"use client";

import React from "react";
import { Toaster } from "sonner";
import { useVoxeraStore } from "@/store/useVoxeraStore";

export const ThemeToaster: React.FC = () => {
  const theme = useVoxeraStore((s) => s.theme);

  return (
    <Toaster
      theme={theme}
      position="bottom-right"
      toastOptions={{
        style:
          theme === "light"
            ? {
                background: "rgba(255, 255, 255, 0.95)",
                border: "1px solid rgba(15, 23, 42, 0.12)",
                color: "#0B0D12",
                boxShadow: "0 10px 30px -10px rgba(15, 23, 42, 0.15)",
              }
            : {
                background: "#141519",
                border: "1px solid rgba(255, 255, 255, 0.08)",
                color: "#FAFAFA",
              },
      }}
    />
  );
};

export default ThemeToaster;

