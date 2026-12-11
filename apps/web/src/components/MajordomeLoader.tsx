import React from "react";
import { MajordomeRobot, type RobotPose } from "./brand/MajordomeRobot";
import { cn } from "./ui/cn";

export interface MajordomeLoaderProps {
  size?: "sm" | "md" | "lg" | "hero";
  /** What Rocky is doing; by default the loading loop (the long show at the hero size). */
  pose?: RobotPose;
  className?: string;
}

const PIXELS = { sm: 22, md: 30, lg: 52, hero: 128 } as const;

// Sparks falling from the thruster: distance, sideways drift, delay and size (in % of the robot).
const SPARKS: ReadonlyArray<{ d: number; s: number; delay: string; r: number }> = [
  { d: 34, s: -4, delay: "0s", r: 5 },
  { d: 48, s: 5, delay: "0.16s", r: 3.5 },
  { d: 40, s: -7, delay: "0.32s", r: 3.5 },
  { d: 30, s: 6, delay: "0.48s", r: 5 },
  { d: 52, s: -2, delay: "0.64s", r: 3 },
  { d: 38, s: 3, delay: "0.8s", r: 4 },
];

/**
 * Rocky at work, with sparks falling from his thruster. The loop poses play a short show of
 * serving, waving and flips; the full-screen size plays the long one (seven acts), so a slow load
 * does not repeat the same gag every few seconds.
 */
export const MajordomeLoader: React.FC<MajordomeLoaderProps> = ({ size = "md", pose, className }) => {
  const pixels = PIXELS[size];
  const shown = pose ?? (size === "hero" ? "loading_long" : "loading");
  // The nozzle sits lower in the state poses' frame than in the loops' (which leave room to jump).
  const nozzleTop = shown === "loading" || shown === "loading_long" ? "86%" : "84%";
  return (
    <div
      data-testid="majordome-loader"
      data-pose={shown}
      aria-hidden="true"
      className={cn("relative flex-shrink-0", className)}
      style={{ width: pixels, height: pixels }}
    >
      <span className="pointer-events-none absolute left-1/2 motion-reduce:hidden" style={{ top: nozzleTop }}>
        {SPARKS.map((spark, index) => (
          <span
            key={index}
            className="exhaust-spark absolute rounded-full"
            style={{
              width: `${(spark.r * pixels) / 100}px`,
              height: `${(spark.r * pixels) / 100}px`,
              ["--d" as string]: `${(spark.d * pixels) / 100}px`,
              ["--s" as string]: `${(spark.s * pixels) / 100}px`,
              animationDelay: spark.delay,
            }}
          />
        ))}
      </span>
      <MajordomeRobot pose={shown} size={pixels} className="relative" />
    </div>
  );
};
