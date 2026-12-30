import type { Metadata } from "next";

/** A shared conversation is for who holds the link: search engines keep nothing of it. */
export const metadata: Metadata = { robots: { index: false, follow: false } };

export default function SharedLayout({ children }: { children: React.ReactNode }) {
  return children;
}
