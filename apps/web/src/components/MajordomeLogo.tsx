import React from "react";
import Link from "next/link";
import { MajordomeRobot } from "./brand/MajordomeRobot";
import { cn } from "./ui/cn";

/** The robot's name: the brand's character, and the default agent. */
export const MASCOT_NAME = "Rocky";

interface MajordomeLogoProps {
  className?: string;
  size?: "sm" | "md" | "lg";
  showWordmark?: boolean;
}

/** Rocky, still: the brand mark. */
export const MajordomeIcon: React.FC<{ className?: string; size?: number; alt?: string }> = ({
  className = "w-6 h-6",
  size = 24,
  alt,
}) => <MajordomeRobot pose="mark" size={size} className={className} title={alt} />;

/**
 * The clickable brand mark every header opens with: icon + wordmark, home link, hover ring. One
 * component so the hover treatment can't drift between the cockpit and the rest of the app again
 * (it had: a ring on the icon itself here vs. a box-shadow on a wrapper div in the settings bar).
 */
export const BrandLink: React.FC<{
  label?: string;
  labelClassName?: string;
  iconClassName?: string;
  className?: string;
}> = ({ label = "Majordome", labelClassName, iconClassName = "h-8 w-8", className }) => (
  <Link href="/" aria-label="Majordome: start page" className={cn("group flex items-center gap-2", className)}>
    <MajordomeIcon
      size={32}
      className={cn(
        "rounded-[22%] p-0.5 ring-1 ring-transparent transition-shadow duration-200 group-hover:ring-brand/50",
        iconClassName
      )}
    />
    <span className={cn("whitespace-nowrap font-display text-base font-semibold tracking-tight text-foreground", labelClassName)}>
      {label}
    </span>
  </Link>
);

const ICON_SIZES = { sm: "w-6 h-6", md: "w-8 h-8", lg: "w-14 h-14" } as const;
const TITLE_SIZES = { sm: "text-base", md: "text-lg", lg: "text-3xl" } as const;

/** Rocky and the "majordome" wordmark, set in the display face with the bow tie's orange dot. */
export const MajordomeLogo: React.FC<MajordomeLogoProps> = ({ className = "", size = "md", showWordmark = true }) => (
  <div className={cn("flex items-center gap-2.5 select-none", className)}>
    <MajordomeIcon className={ICON_SIZES[size]} alt={showWordmark ? undefined : `${MASCOT_NAME}, the Majordome robot`} />
    {showWordmark && (
      <span className={cn("font-display font-semibold tracking-tight text-foreground", TITLE_SIZES[size])}>
        majordome<span className="text-brand">.</span>
      </span>
    )}
  </div>
);
