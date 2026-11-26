import type { Metadata } from "next";
import { Plus_Jakarta_Sans, Geist, JetBrains_Mono } from "next/font/google";
import { ThemeToaster } from "@/components/ThemeToaster";
import SmoothScroll from "@/components/SmoothScroll";
import "./globals.css";

const plusJakarta = Plus_Jakarta_Sans({
  variable: "--font-display",
  subsets: ["latin"],
  weight: ["400", "500", "600", "700", "800"],
});

const geistSans = Geist({
  variable: "--font-sans",
  subsets: ["latin"],
});

const jetbrainsMono = JetBrains_Mono({
  variable: "--font-mono",
  subsets: ["latin"],
});

export const metadata: Metadata = {
  title: "Voxera — AI Voice Agent Builder & Adversarial Verification Platform",
  description:
    "Industrial-grade AI Voice Agent Builder with LeetCode-style Adversarial Verification, Real-Time WebRTC Streaming, and Autonomous Self-Healing.",
  manifest: "/manifest.json",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="en"
      suppressHydrationWarning
      className={`dark ${plusJakarta.variable} ${geistSans.variable} ${jetbrainsMono.variable}`}
    >
      <head>
        <link rel="manifest" href="/manifest.json" />
        <meta name="theme-color" content="#060608" />
      </head>
      <body
        suppressHydrationWarning
        className="min-h-screen w-full text-[var(--text-primary)] font-sans antialiased selection:bg-white selection:text-black overflow-x-hidden overflow-y-auto"
      >
        <SmoothScroll />
        {children}
        <ThemeToaster />
      </body>
    </html>
  );
}
