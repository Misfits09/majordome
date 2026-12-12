import React from "react";
import { cn } from "../ui/cn";
import { ROBOT_ART, type RobotPose } from "./robotArt";

export type { RobotPose };

export interface MajordomeRobotProps {
  /** What the robot is doing: the still logo ("mark"), a session state, or a loader. */
  pose?: RobotPose;
  size?: number;
  className?: string;
  /** The pose whose frame to draw in, so poses that replace each other keep one size and place. */
  frameOf?: RobotPose;
  /** Spoken name of the picture; without one the robot is decoration and hidden from screen readers. */
  title?: string;
}

/**
 * The Majordome robot. Its poses are drawn by scripts/brand/build.py (robotArt.ts) and animated
 * by majordome-motion.css, both loaded once by the root layout; the colours follow the theme
 * through the --mj-* variables in globals.css.
 */
export const MajordomeRobot: React.FC<MajordomeRobotProps> = ({ pose = "mark", size = 24, className, frameOf = pose, title }) => {
  const art = ROBOT_ART[pose];
  return (
    <svg
      viewBox={ROBOT_ART[frameOf].viewBox}
      width={size}
      height={size}
      className={cn(art.className, className)}
      style={{ overflow: "visible" }}
      role={title ? "img" : undefined}
      aria-label={title}
      aria-hidden={title ? undefined : true}
      data-pose={pose}
      // The markup is the build script's own drawing, never user input: React has no way to
      // mount an SVG fragment string other than this.
      dangerouslySetInnerHTML={{ __html: art.markup }}
    />
  );
};
