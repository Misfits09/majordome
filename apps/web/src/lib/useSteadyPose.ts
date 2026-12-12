import { useEffect, useRef, useState } from "react";
import type { RobotPose } from "../components/brand/robotArt";

/** The shortest time a pose stays: anything briefer reads as a flicker. */
const HOLD_MS = 700;
/** How long nothing must happen before the robot goes back to his loading show. */
const QUIET_MS = 1500;

/**
 * The pose to draw, given the one the conversation calls for. Steps follow each other within
 * milliseconds, with an instant of "nothing in progress" between two of them; drawing each change
 * as it comes makes the robot flash from one pose to the other and back.
 */
export function useSteadyPose(wanted: RobotPose): RobotPose {
  const [shown, setShown] = useState(wanted);
  const shownSince = useRef(Number.NEGATIVE_INFINITY);

  useEffect(() => {
    if (wanted === shown) return;
    const held = performance.now() - shownSince.current;
    const delay = Math.max(0, HOLD_MS - held, wanted === "loading" ? QUIET_MS : 0);
    const timer = setTimeout(() => {
      shownSince.current = performance.now();
      setShown(wanted);
    }, delay);
    return () => clearTimeout(timer);
  }, [wanted, shown]);

  return shown;
}
