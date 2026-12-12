import React from "react";
import { MajordomeRobot, type RobotPose } from "./brand/MajordomeRobot";
import { useSteadyPose } from "../lib/useSteadyPose";
import { cn } from "./ui/cn";

export interface MajordomeLoaderProps {
  size?: "sm" | "md" | "lg" | "hero";
  /** What Rocky is doing; by default the loading loop (the long show at the hero size). */
  pose?: RobotPose;
  className?: string;
}

const PIXELS = { sm: 22, md: 30, lg: 52, hero: 128 } as const;

/**
 * Rocky at work, with sparks falling from his thruster. The loop poses play a short show of
 * serving, waving and flips; the full-screen size plays the long one (seven acts), so a slow load
 * does not repeat the same gag every few seconds.
 */
export const MajordomeLoader: React.FC<MajordomeLoaderProps> = ({ size = "md", pose, className }) => {
  const pixels = PIXELS[size];
  const shown = useSteadyPose(pose ?? (size === "hero" ? "loading_long" : "loading"));
  // The loops' own frame leaves room to jump, so he is drawn smaller in it. Beside a conversation
  // he goes from the loop to the state poses and back: there every pose takes theirs.
  const frameOf = pose ? "idle" : shown;
  return (
    <div
      data-testid="majordome-loader"
      data-pose={shown}
      aria-hidden="true"
      className={cn("flex-shrink-0", className)}
      style={{ width: pixels, height: pixels }}
    >
      <MajordomeRobot pose={shown} frameOf={frameOf} size={pixels} className="mj--exhaust" />
    </div>
  );
};
