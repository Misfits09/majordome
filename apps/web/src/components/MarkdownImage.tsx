"use client";

import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { ExternalLink, ImageIcon } from "lucide-react";
import { isTrustedHost, loadRemoteImage, remoteImageUrl, trustedImageHosts } from "../lib/remote-images";

/** False where nobody is signed in (a public session link): the API loads no image for them. */
export const CanLoadRemoteImages = createContext(true);

/** Where the link around an image leads (`[![alt](image)](link)`); null without one. */
export const ImageLink = createContext<string | null>(null);

const IMAGE_CLASS = "my-2 max-w-full rounded-lg border border-surface-border";

function LinkedImage({ src, alt }: { src: string; alt: string }) {
  const link = useContext(ImageLink);
  // eslint-disable-next-line @next/next/no-img-element -- a blob address or one of the API, of a size nobody knows
  const image = <img src={src} alt={alt} className={IMAGE_CLASS} />;
  if (!link) return image;
  return (
    <a href={link} target="_blank" rel="noopener noreferrer" className="inline-block">
      {image}
    </a>
  );
}

/** Names the site: it is not the one the image comes from. */
function linkLabel(link: string): string {
  const host = remoteImageUrl(link)?.hostname;
  return host ? `Link to ${host}` : "Link";
}

function OutwardLink({ href, children }: { href: string; children: React.ReactNode }) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1 font-medium text-brand underline underline-offset-3 [overflow-wrap:anywhere]"
    >
      {children} <ExternalLink className="h-3 w-3 shrink-0" aria-hidden="true" />
    </a>
  );
}

function RemoteImage({ url, alt }: { url: URL; alt: string }) {
  const canLoad = useContext(CanLoadRemoteImages);
  const link = useContext(ImageLink);
  const [shown, setShown] = useState<string | null>(null);
  const [state, setState] = useState<"waiting" | "loading" | "failed">("waiting");
  const address = url.href;
  const host = url.hostname;

  const load = useCallback(async (automatic: boolean) => {
    setState("loading");
    try {
      setShown(URL.createObjectURL(await loadRemoteImage(address, automatic)));
    } catch {
      // A trusted host that redirects elsewhere still loads, but on a click.
      setState(automatic ? "waiting" : "failed");
    }
  }, [address]);

  useEffect(() => {
    if (!canLoad) return;
    let left = false;
    void trustedImageHosts().then((hosts) => {
      if (!left && isTrustedHost(host, hosts)) void load(true);
    });
    return () => {
      left = true;
    };
  }, [canLoad, host, load]);

  useEffect(() => () => void (shown && URL.revokeObjectURL(shown)), [shown]);

  if (shown) return <LinkedImage src={shown} alt={alt} />;
  return (
    <span
      data-testid="remote-image"
      className="my-1 inline-flex max-w-full flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-surface-border bg-surface-elevated px-2.5 py-1.5 text-xs text-neutral-600 dark:text-neutral-300"
    >
      <ImageIcon className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span className="min-w-0 [overflow-wrap:anywhere]">
        {alt ? `${alt} ` : "Image "}
        <span className="text-neutral-500 dark:text-neutral-400">from {host}</span>
      </span>
      {canLoad && state !== "failed" && (
        <button
          type="button"
          onClick={() => void load(false)}
          disabled={state === "loading"}
          className="cursor-pointer font-medium text-brand underline underline-offset-3 hover:text-brand-hover"
        >
          {state === "loading" ? "Loading…" : "Load image"}
        </button>
      )}
      {state === "failed" && <span role="status">It could not be loaded.</span>}
      {(!canLoad || state === "failed") && (
        <OutwardLink href={address}>Open it</OutwardLink>
      )}
      {link && <OutwardLink href={link}>{linkLabel(link)}</OutwardLink>}
    </span>
  );
}

/** An image in an answer: at once when this site serves it, on request from anywhere else. */
export function MarkdownImage({ src, alt }: { src?: string; alt?: string }) {
  if (!src) return <>{alt}</>;
  const remote = remoteImageUrl(src);
  if (remote) return <RemoteImage key={remote.href} url={remote} alt={alt ?? ""} />;
  return <LinkedImage src={src} alt={alt ?? ""} />;
}
