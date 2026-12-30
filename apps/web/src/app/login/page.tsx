"use client";

import React, { useCallback, useState, useEffect, Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { MajordomeRobot } from "../../components/brand/MajordomeRobot";
import { Button } from "../../components/ui/Button";
import { changePasswordUrl, invitationIn, safeReturnPath } from "../../lib/return-path";
import { KeyRound, ShieldAlert, ArrowRight, Loader2 } from "lucide-react";

interface AvailableProviders {
  google: boolean;
  github: boolean;
  oidc: boolean;
  devLogin: boolean;
  local: boolean;
}

const ERROR_DESCRIPTIONS: Record<string, string> = {
  AccessDenied:
    "Access denied: this account is not known here, or its e-mail domain is not allowed. Ask an administrator for an invitation.",
  Configuration:
    "Authentication provider configuration error. Please contact your system administrator.",
  OAuthSignin: "Could not start sign-in process with identity provider.",
  OAuthCallback: "Error completing verification with identity provider.",
  OAuthCreateAccount: "Could not provision user identity from OAuth account.",
  EmailCreateAccount: "Could not provision user identity from email.",
  Callback: "Authentication callback failed.",
  OAuthAccountNotLinked:
    "This email is already associated with an account using a different sign-in method.",
  EmailNotVerified: "Your identity provider has not verified this e-mail address. Verify it there, then try again.",
  GithubSignInDisabled: "Signing in with GitHub is not enabled here.",
  AccessEnded: "Your access to this organization was ended. Ask an administrator for an invitation.",
  SignInUnavailable: "Sign-in is not available right now. Try again in a moment.",
  SessionRequired: "Please sign in to access this page.",
};

function ssoLoginUrl(provider: string, returnTo: string): string {
  return `/api/auth/${provider}/login?redirect_uri=${encodeURIComponent(returnTo)}`;
}

function LoginForm() {
  const searchParams = useSearchParams();
  const urlError = searchParams.get("error");
  // The page (an invitation, for instance) that sent the person here; the API checks it.
  const returnTo = searchParams.get("return_to") || "/";
  const goBack = () => window.location.assign(safeReturnPath(returnTo));

  const [username, setUsername] = useState("developer");
  const [orgId, setOrgId] = useState("default_org");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(
    urlError ? ERROR_DESCRIPTIONS[urlError] || `Authentication error: ${urlError}` : null
  );

  const [providers, setProviders] = useState<AvailableProviders | null>(null);
  const [loadingProviders, setLoadingProviders] = useState(true);

  const loadProviders = useCallback(async () => {
    const res = await fetch("/api/auth/configured-providers").catch(() => null);
    setProviders(res?.ok ? await res.json().catch(() => null) : null);
    setLoadingProviders(false);
  }, []);

  useEffect(() => {
    void loadProviders();
  }, [loadProviders]);

  const handleDevSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setIsSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await fetch("/api/auth/dev-login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username,
          org_id: orgId,
          roles: ["member", "admin"],
        }),
      });
      if (res.ok) {
        goBack();
      } else {
        const data = await res.json().catch(() => ({}));
        setErrorMsg(data.detail || `Could not sign in (HTTP ${res.status}).`);
      }
    } catch {
      setErrorMsg("An unexpected connection error occurred.");
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleLocalSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setIsSubmitting(true);
    setErrorMsg(null);
    try {
      const res = await fetch("/api/auth/local/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, invitation: invitationIn(safeReturnPath(returnTo)) }),
      });
      const data = await res.json().catch(() => ({}));
      if (res.ok) {
        if (data.must_change_password) window.location.assign(changePasswordUrl(safeReturnPath(returnTo)));
        // Used by this sign-in: its page would say that it does not work any more.
        else if (data.invitation_accepted) window.location.assign("/");
        else goBack();
      } else {
        setErrorMsg(typeof data.detail === "string" ? data.detail : "Could not sign in.");
      }
    } catch {
      setErrorMsg("An unexpected connection error occurred.");
    } finally {
      setIsSubmitting(false);
    }
  };

  const hasAnySSO =
    Boolean(providers?.google) || Boolean(providers?.github) || Boolean(providers?.oidc);

  return (
    <div className="w-full max-w-md p-8 rounded-2xl bg-surface-card border border-surface-border shadow-2xl space-y-6">
      <div className="text-center space-y-2">
        <div className="flex justify-center mb-2">
          <MajordomeRobot pose="idle" size={88} title="Rocky, the Majordome robot" />
        </div>
        <h1 className="text-3xl font-display font-semibold text-foreground tracking-tight">
          majordome<span className="text-brand">.</span>
        </h1>
        <p className="text-sm text-neutral-500 dark:text-neutral-400">
          Rocky, your engineering butler, is ready to serve.
        </p>
      </div>

      {errorMsg && (
        <div
          role="alert"
          className="flex items-center gap-2 p-3 rounded-lg bg-rose-500/10 border border-rose-500/20 text-rose-700 dark:text-rose-300 text-xs"
        >
          <ShieldAlert className="w-4 h-4 shrink-0" />
          <span>{errorMsg}</span>
        </div>
      )}

      {loadingProviders ? (
        <div className="flex items-center justify-center py-8">
          <Loader2 className="w-6 h-6 animate-spin text-brand" />
        </div>
      ) : !providers ? (
        <div role="alert" className="space-y-3 text-center" data-testid="providers-unavailable">
          <p className="text-sm text-foreground">The server does not answer, so nobody can sign in now.</p>
          <Button
            onClick={() => {
              setLoadingProviders(true);
              void loadProviders();
            }}
          >
            Try again
          </Button>
        </div>
      ) : (
        <>
          {hasAnySSO && (
            <div className="space-y-3">
              {/* Google Workspace */}
              {providers?.google && (
                <button
                  type="button"
                  onClick={() => {
                    window.location.href = ssoLoginUrl("google", returnTo);
                  }}
                  className="w-full py-2.5 px-4 rounded-xl bg-surface-elevated hover:bg-surface-border text-foreground border border-surface-border font-medium text-xs flex items-center justify-center gap-2 transition-colors cursor-pointer"
                >
                  <svg className="w-4 h-4" viewBox="0 0 24 24">
                    <path
                      fill="#4285F4"
                      d="M23.745 12.27c0-.7-.06-1.4-.19-2.07H12v4.51h6.6c-.29 1.52-1.14 2.82-2.4 3.68v3.05h3.88c2.27-2.09 3.66-5.17 3.66-9.17z"
                    />
                    <path
                      fill="#34A853"
                      d="M12 24c3.24 0 5.95-1.08 7.93-2.91l-3.88-3.05c-1.08.72-2.45 1.16-4.05 1.16-3.12 0-5.77-2.1-6.72-4.93H1.25v3.15C3.26 21.36 7.34 24 12 24z"
                    />
                    <path
                      fill="#FBBC05"
                      d="M5.28 14.27c-.25-.72-.38-1.49-.38-2.27s.13-1.55.38-2.27V6.58H1.25C.45 8.18 0 9.98 0 12s.45 3.82 1.25 5.42l4.03-3.15z"
                    />
                    <path
                      fill="#EA4335"
                      d="M12 4.75c1.77 0 3.35.61 4.6 1.8l3.42-3.42C17.95 1.19 15.24 0 12 0 7.34 0 3.26 2.64 1.25 6.58l4.03 3.15c.95-2.83 3.6-4.98 6.72-4.98z"
                    />
                  </svg>
                  <span>Sign in with Google Workspace</span>
                </button>
              )}

              {/* Corporate SSO (OIDC) */}
              {providers?.oidc && (
                <button
                  type="button"
                  onClick={() => {
                    window.location.href = ssoLoginUrl("oidc", returnTo);
                  }}
                  className="w-full py-2.5 px-4 rounded-xl bg-surface-elevated hover:bg-surface-border text-foreground border border-surface-border font-medium text-xs flex items-center justify-center gap-2 transition-colors cursor-pointer"
                >
                  <KeyRound className="w-4 h-4 text-brand" />
                  <span>Sign in with Corporate SSO (OIDC)</span>
                </button>
              )}

              {/* GitHub */}
              {providers?.github && (
                <button
                  type="button"
                  onClick={() => {
                    window.location.href = ssoLoginUrl("github", returnTo);
                  }}
                  className="w-full py-2.5 px-4 rounded-xl bg-surface-elevated hover:bg-surface-border text-foreground border border-surface-border font-medium text-xs flex items-center justify-center gap-2 transition-colors cursor-pointer"
                >
                  <svg className="w-4 h-4" fill="currentColor" viewBox="0 0 24 24">
                    <path
                      fillRule="evenodd"
                      clipRule="evenodd"
                      d="M12 2C6.477 2 2 6.484 2 12.017c0 4.425 2.865 8.18 6.839 9.504.5.092.682-.217.682-.483 0-.237-.008-.868-.013-1.703-2.782.605-3.369-1.343-3.369-1.343-.454-1.158-1.11-1.466-1.11-1.466-.908-.62.069-.608.069-.608 1.003.07 1.53 1.032 1.53 1.032.892 1.53 2.341 1.088 2.91.832.092-.647.35-1.088.636-1.338-2.22-.253-4.555-1.113-4.555-4.951 0-1.093.39-1.988 1.029-2.688-.103-.253-.446-1.272.098-2.65 0 0 .84-.27 2.75 1.026A9.564 9.564 0 0112 6.844c.85.004 1.705.115 2.504.337 1.909-1.296 2.747-1.027 2.747-1.027.546 1.379.202 2.398.1 2.651.64.7 1.028 1.595 1.028 2.688 0 3.848-2.339 4.695-4.566 4.943.359.309.678.92.678 1.855 0 1.338-.012 2.419-.012 2.747 0 .268.18.58.688.482A10.019 10.019 0 0022 12.017C22 6.484 17.522 2 12 2z"
                    />
                  </svg>
                  <span>Sign in with GitHub</span>
                </button>
              )}
            </div>
          )}

          {providers?.local && (
            <form onSubmit={handleLocalSubmit} className="space-y-4 pt-1" data-testid="local-login">
              <div>
                <label htmlFor="local-email" className="block text-xs text-neutral-500 dark:text-neutral-400 mb-1">
                  E-mail
                </label>
                <input
                  id="local-email"
                  type="email"
                  autoComplete="username"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  required
                  className="w-full px-3 py-2 rounded-lg bg-surface-subnav border border-surface-border text-xs font-mono text-foreground focus:outline-none focus:border-brand"
                />
              </div>
              <div>
                <label htmlFor="local-password" className="block text-xs text-neutral-500 dark:text-neutral-400 mb-1">
                  Password
                </label>
                <input
                  id="local-password"
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                  className="w-full px-3 py-2 rounded-lg bg-surface-subnav border border-surface-border text-xs font-mono text-foreground focus:outline-none focus:border-brand"
                />
              </div>
              <button
                type="submit"
                disabled={isSubmitting}
                className="w-full py-2.5 px-4 rounded-xl bg-brand hover:bg-brand-hover text-white font-medium text-xs flex items-center justify-center gap-2 transition-all shadow-md cursor-pointer disabled:opacity-50"
              >
                <span>{isSubmitting ? "Signing in..." : "Sign in"}</span>
                <ArrowRight className="w-4 h-4" />
              </button>
            </form>
          )}

          {(hasAnySSO || providers?.local) && providers?.devLogin && (
            <div className="relative flex items-center justify-center my-4">
              <div className="border-t border-surface-border w-full" />
              <span className="bg-surface-card px-3 text-[12px] text-neutral-400 absolute">
                OR TRY IT WITHOUT AN ACCOUNT
              </span>
            </div>
          )}

          {/* Direct Developer Auth Form */}
          {providers?.devLogin && (
            <form onSubmit={handleDevSubmit} className="space-y-4 pt-1" data-testid="dev-login">
              <p className="text-xs text-neutral-500 dark:text-neutral-400">
                This is a trial: anyone who opens this page signs in as an administrator, without a password.
              </p>
              <div>
                <label className="block text-xs text-neutral-500 dark:text-neutral-400 mb-1">
                  Your name
                </label>
                <input aria-label="Your name"
                  type="text"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="e.g. ada"
                  required
                  className="w-full px-3 py-2 rounded-lg bg-surface-subnav border border-surface-border text-xs font-mono text-foreground focus:outline-none focus:border-brand"
                />
              </div>

              <div>
                <label className="block text-xs text-neutral-500 dark:text-neutral-400 mb-1">
                  Organization
                </label>
                <input aria-label="Organization"
                  type="text"
                  value={orgId}
                  onChange={(e) => setOrgId(e.target.value)}
                  placeholder="e.g. acme-corp"
                  required
                  className="w-full px-3 py-2 rounded-lg bg-surface-subnav border border-surface-border text-xs font-mono text-foreground focus:outline-none focus:border-brand"
                />
              </div>

              <button
                type="submit"
                disabled={isSubmitting}
                className="w-full py-2.5 px-4 rounded-xl bg-brand hover:bg-brand-hover text-white font-medium text-xs flex items-center justify-center gap-2 transition-all shadow-md cursor-pointer disabled:opacity-50"
              >
                <span>{isSubmitting ? "Signing in..." : "Sign in"}</span>
                <ArrowRight className="w-4 h-4" />
              </button>
            </form>
          )}

          {!hasAnySSO && !providers?.devLogin && !providers?.local && (
            <div className="text-center py-6 text-xs text-neutral-400">
              No authentication providers are enabled for this deployment.
            </div>
          )}
        </>
      )}
    </div>
  );
}

export default function LoginPage() {
  return (
    <div className="min-h-dvh flex items-center justify-center bg-void p-4">
      <Suspense
        fallback={
          <div className="w-full max-w-md p-8 rounded-2xl bg-surface-card border border-surface-border shadow-2xl flex items-center justify-center py-16">
            <Loader2 className="w-6 h-6 animate-spin text-brand" />
          </div>
        }
      >
        <LoginForm />
      </Suspense>
    </div>
  );
}
