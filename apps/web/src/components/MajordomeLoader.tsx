import React from "react";
import { MajordomeRobot } from "./brand/MajordomeRobot";
import { cn } from "./ui/cn";

export interface MajordomeLoaderProps {
  size?: "sm" | "md" | "lg" | "hero";
  className?: string;
}

const PIXELS = { sm: 22, md: 30, lg: 44, hero: 128 } as const;

/**
 * Rocky at work: a short loop of serving, waving and flips. The full-screen size plays the long
 * show (seven acts), so a slow load does not repeat the same gag every few seconds.
 */
export const MajordomeLoader: React.FC<MajordomeLoaderProps> = ({ size = "md", className }) => (
  <div data-testid="majordome-loader" aria-hidden="true" className={cn("flex-shrink-0", className)}>
    <MajordomeRobot pose={size === "hero" ? "loading_long" : "loading"} size={PIXELS[size]} />
  </div>
);
