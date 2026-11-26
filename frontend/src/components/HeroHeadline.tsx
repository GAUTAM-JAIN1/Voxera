"use client";

import React, { useEffect, useState } from "react";

const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

const WORDS_PLAIN = ["Voice", "agents", "that"];
const PHRASES = [
  "survive the real world.",
  "never hallucinate.",
  "pass every attack.",
];

export const HeroHeadline: React.FC = () => {
  const [activeIdx, setActiveIdx] = useState(0);
  const [prevIdx, setPrevIdx] = useState<number | null>(null);

  useEffect(() => {
    const timer = setInterval(() => {
      setActiveIdx((curr) => {
        setPrevIdx(curr);
        return (curr + 1) % PHRASES.length;
      });
    }, 4000);

    return () => clearInterval(timer);
  }, []);

  return (
    <div className="mx-auto flex max-w-3xl flex-col items-center text-center">
      {/* Main Title */}
      <h1
        className="font-display font-bold text-[#FAFAFA]"
        style={{ ...DISPLAY, fontSize: "clamp(2.1rem, 4.6vw, 3.5rem)", letterSpacing: "-0.035em", lineHeight: 1.12 }}
      >
        <span className="block">
          {WORDS_PLAIN.map((word, i) => (
            <React.Fragment key={word}>
              <span className="vx-hero-word" style={{ animationDelay: `${180 + i * 80}ms` }}>
                {word}
              </span>{" "}
            </React.Fragment>
          ))}
        </span>

        {/* Calm 4-second vertical blur-dissolve rotating slot (zero layout shift, fixed line height) */}
        <span className="vx-hero-word relative block h-[1.18em] overflow-hidden align-top" style={{ animationDelay: "420ms" }}>
          <span className="grid grid-cols-1 grid-rows-1 justify-items-center h-full w-full">
            {PHRASES.map((phrase, idx) => {
              const isActive = idx === activeIdx;
              const isPrev = idx === prevIdx;
              let transformStyle = "translate3d(0, 24px, 0)";
              let opacity = 0;
              let filter = "blur(8px)";

              if (isActive) {
                transformStyle = "translate3d(0, 0, 0)";
                opacity = 1;
                filter = "blur(0px)";
              } else if (isPrev) {
                transformStyle = "translate3d(0, -24px, 0)";
                opacity = 0;
                filter = "blur(8px)";
              }

              return (
                <span
                  key={phrase}
                  className="col-start-1 row-start-1 vx-chrome-text transition-all duration-700 ease-[cubic-bezier(0.16,1,0.3,1)] whitespace-nowrap"
                  style={{
                    transform: transformStyle,
                    opacity,
                    filter,
                    pointerEvents: isActive ? "auto" : "none",
                  }}
                >
                  {phrase}
                </span>
              );
            })}
          </span>
        </span>
      </h1>

      {/* Subtitle */}
      <p
        className="vx-fade-up mt-4 max-w-lg text-sm sm:text-[15px] leading-relaxed text-zinc-400"
        style={{ "--d": "950ms" } as React.CSSProperties}
      >
        Type what you need, upload your catalog, and watch Voxera build, attack-test, and ship your agent in seconds.
      </p>
    </div>
  );
};

export default HeroHeadline;

