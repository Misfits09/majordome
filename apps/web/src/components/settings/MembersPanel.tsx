"use client";

import React, { useCallback, useEffect, useState } from "react";
import { IdCard, ShieldCheck, AlertCircle, KeyRound, RefreshCw, UserMinus } from "lucide-react";
import { useAccess } from "../../lib/access";
import { sendJson } from "../../lib/external-sources";
import { useAuth } from "../AuthProvider";
import { Badge } from "../ui/Badge";
import { useConfirm } from "../ui/ConfirmDialog";
import { IconButton } from "../ui/IconButton";
import { Modal } from "../ui/Modal";
import { CopyBlock } from "../missions/SecretDialog";
import { FormerMembersPanel } from "./FormerMembersPanel";
import { InvitesPanel } from "./InvitesPanel";
import { CapabilitiesPanel } from "./CapabilitiesPanel";
import { IDENTITY_PROVIDER, type IdentityProvider } from "./IdentityProviderPanel";

interface OrgUser {
  id: string;
  email: string;
  name: string;
  role: string;
  created_at: number;
  /** Their role and teams come from their groups at the identity provider. */
  follows_groups?: boolean;
  /** The identity provider adds and deactivates them (SCIM). */
  provisioned?: boolean;
}

const ROLES = ["owner", "admin", "member", "viewer"] as const;

const ROLE_LABEL: Record<string, string> = {
  owner: "Owner",
  admin: "Admin",
  member: "Member",
  viewer: "Viewer",
};

interface RemovedMember {
  email: string;
  revoked: Record<string, number>;
  guest_tokens: string[];
  still_working: string[];
}

function removalNotice({ email, revoked, guest_tokens, still_working }: RemovedMember): string {
  const parts = [`${email} was removed.`];
  if (guest_tokens.length) parts.push(`The guest API tokens they had made stopped working: ${guest_tokens.join(", ")}.`);
  if (revoked.scim_tokens) parts.push("The provisioning tokens they had made stopped working: create another under Identity provider.");
  if (still_working.length) parts.push(`Some of their work could not be stopped (${still_working.join(", ")}).`);
  return parts.join(" ");
}

/** The organization's members and their roles, invitations, and what each role may do. */
export function MembersPanel() {
  const { isAdmin } = useAccess();

  const [users, setUsers] = useState<OrgUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [savingId, setSavingId] = useState<string | null>(null);
  const [removals, setRemovals] = useState(0);
  const [newPassword, setNewPassword] = useState<{ email: string; password: string } | null>(null);
  const [passwordSignIn, setPasswordSignIn] = useState(false);
  const [groupsMapped, setGroupsMapped] = useState(false);
  const closePassword = useCallback(() => setNewPassword(null), []);
  const [confirm, dialog] = useConfirm();
  const me = useAuth().user?.user_id;

  const fetchUsers = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await fetch("/v1/admin/users");
      if (!res.ok) throw new Error(`Failed to load users (${res.status})`);
      const data = await res.json();
      setUsers(data.users || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load users");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void fetchUsers();
    fetch("/api/auth/configured-providers")
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => setPasswordSignIn(Boolean(data?.local)))
      .catch(() => undefined);
    fetch(IDENTITY_PROVIDER)
      .then((res) => (res.ok ? (res.json() as Promise<IdentityProvider>) : null))
      .then((data) => setGroupsMapped(Boolean(data?.mappings.length)))
      .catch(() => undefined);
  }, []);

  const letGroupsDecide = async (user: OrgUser) => {
    const agreed = await confirm({
      title: `Let their groups decide for ${user.email}?`,
      message:
        "Their role becomes what their groups at the identity provider give, or Member when none gives one. " +
        "Teams they were put in by hand stay. Setting a role by hand undoes it.",
      confirmLabel: "Let groups decide",
    });
    if (!agreed) return;
    setSavingId(user.id);
    setError(null);
    try {
      const { user: now } = await sendJson<{ user: OrgUser }>(`/v1/admin/users/${encodeURIComponent(user.id)}`, "PATCH", { follows_groups: true });
      setNotice(`${user.email} follows their groups now: ${ROLE_LABEL[now.role] ?? now.role}.`);
      await fetchUsers();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not change the member");
    } finally {
      setSavingId(null);
    }
  };

  const changeRole = async (userId: string, role: string) => {
    const user = users.find((u) => u.id === userId);
    if (user?.follows_groups) {
      const agreed = await confirm({
        title: `Set the role of ${user.email} by hand?`,
        message: "Their groups at the identity provider will change neither their role nor their teams any more.",
        confirmLabel: "Set by hand",
      });
      if (!agreed) return;
    }
    setSavingId(userId);
    setError(null);
    setNotice(null);
    try {
      const res = await fetch(`/v1/admin/users/${userId}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ role }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Failed to update role (${res.status})`);
      setUsers((prev) => prev.map((u) => (u.id === userId ? { ...u, role, follows_groups: false } : u)));
      setNotice(data.note || "Role updated.");
      setTimeout(() => setNotice(null), 6000);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update role");
      // Re-sync so the UI reflects the server's actual state after a rejected change.
      void fetchUsers();
    } finally {
      setSavingId(null);
    }
  };

  const remove = async (user: OrgUser) => {
    const agreed = await confirm({
      title: `Remove ${user.email}?`,
      message:
        "Their sign-ins, API tokens, keys, connected accounts and runners stop working at once, and their missions are paused. " +
        "Their sessions and agents are kept: you can give them to somebody else under Former members.",
      confirmLabel: "Remove",
      tone: "danger",
    });
    if (!agreed) return;
    setSavingId(user.id);
    setError(null);
    try {
      const removed = await sendJson<RemovedMember>(`/v1/admin/users/${encodeURIComponent(user.id)}`, "DELETE");
      setNotice(removalNotice(removed));
      setRemovals((n) => n + 1);
      await fetchUsers();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not remove the member");
    } finally {
      setSavingId(null);
    }
  };

  const resetPassword = async (user: OrgUser) => {
    const agreed = await confirm({
      title: `Reset the password of ${user.email}?`,
      message: "Their password stops working. You are shown a temporary one to hand them, which they change at their next sign-in.",
      confirmLabel: "Reset password",
      tone: "danger",
    });
    if (!agreed) return;
    setSavingId(user.id);
    setError(null);
    try {
      const made = await sendJson<{ temporary_password: string }>(`/v1/admin/users/${encodeURIComponent(user.id)}/reset-password`, "POST");
      setNewPassword({ email: user.email, password: made.temporary_password });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not reset the password");
    } finally {
      setSavingId(null);
    }
  };

  return (
    <div className="space-y-10">
      {dialog}
      {newPassword && (
        <Modal title={`Temporary password of ${newPassword.email}`} onClose={closePassword} className="sm:max-w-md" testId="temporary-password">
          <div className="space-y-2 p-5">
            <p className="text-xs text-foreground">It is shown only now. Give it to them in a private way.</p>
            <CopyBlock label="Temporary password" text={newPassword.password} testId="temporary-password-value" />
          </div>
        </Modal>
      )}
      <div className="flex justify-end">
        <button
          type="button"
          onClick={() => void fetchUsers()}
          className="flex items-center gap-1.5 rounded-lg border border-border bg-surface-elevated px-3 py-1.5 text-xs text-foreground transition-all hover:bg-surface-elevated/80"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
          <span>Refresh</span>
        </button>
      </div>

      {error && (
        <div className="flex items-center gap-2 rounded-lg border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-300">
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span role="alert">{error}</span>
        </div>
      )}
      {notice && (
        <div
          data-testid="role-change-notice"
          role="status"
          className="flex items-center gap-2 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-300"
        >
          <ShieldCheck className="w-4 h-4 shrink-0" />
          <span>{notice}</span>
        </div>
      )}

      <div className="rounded-lg border border-border bg-surface-card relative overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="bg-surface/60 text-muted-foreground text-[11px]">
            <tr>
              <th className="text-left px-4 py-2">Member</th>
              <th className="text-left px-4 py-2">Email</th>
              <th className="text-left px-4 py-2 w-48">Role</th>
              <th className="px-4 py-2">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {loading && users.length === 0 ? (
              <tr>
                <td colSpan={4} className="px-4 py-6 text-center text-muted-foreground">
                  Loading members…
                </td>
              </tr>
            ) : users.length === 0 && !error ? (
              <tr>
                <td colSpan={4} className="px-4 py-6 text-center text-muted-foreground">
                  No members found.
                </td>
              </tr>
            ) : (
              users.map((user) => (
                <tr key={user.id} className="border-t border-border/50">
                  <td className="px-4 py-2 text-foreground">
                    <span className="block">{user.name || "—"}</span>
                    {(user.provisioned || user.follows_groups) && (
                      <span className="mt-1 flex flex-wrap gap-1" data-testid={`managed-${user.id}`}>
                        {user.provisioned && <Badge title="The identity provider adds and deactivates them">Identity provider</Badge>}
                        {user.follows_groups && <Badge title="Their groups at the identity provider decide their role and teams">Role by groups</Badge>}
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-2 text-muted-foreground">{user.email}</td>
                  <td className="px-4 py-2">
                    <select
                      data-testid={`user-role-${user.id}`}
                      aria-label={`Role of ${user.email}`}
                      disabled={!isAdmin || savingId === user.id}
                      value={user.role}
                      onChange={(e) => void changeRole(user.id, e.target.value)}
                      className="w-full px-2 py-1 rounded-lg border border-border bg-void text-xs text-foreground focus:outline-none focus:border-cyan disabled:opacity-60 cursor-pointer"
                    >
                      {ROLES.map((role) => (
                        <option key={role} value={role}>
                          {ROLE_LABEL[role] ?? role}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="whitespace-nowrap px-4 py-2 text-right">
                    {isAdmin && groupsMapped && !user.follows_groups && (
                      <IconButton label={`Let their groups decide for ${user.email}`} disabled={savingId === user.id} onClick={() => void letGroupsDecide(user)}>
                        <IdCard className="h-4 w-4" aria-hidden="true" />
                      </IconButton>
                    )}
                    {isAdmin && passwordSignIn && user.id !== me && (
                      <IconButton
                        label={`Reset the password of ${user.email}`}
                        disabled={savingId === user.id}
                        onClick={() => void resetPassword(user)}
                      >
                        <KeyRound className="h-4 w-4" aria-hidden="true" />
                      </IconButton>
                    )}
                    {isAdmin && user.id !== me && (
                      <IconButton
                        label={`Remove ${user.email}`}
                        disabled={savingId === user.id}
                        onClick={() => void remove(user)}
                      >
                        <UserMinus className="h-4 w-4" aria-hidden="true" />
                      </IconButton>
                    )}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      <p className="text-[12px] text-muted-foreground">
        A role change applies to the member&apos;s open sessions within 15 seconds. The last
        owner and administrator of an organization can be neither demoted nor removed, and only an owner
        can make or remove an owner.
      </p>

      <FormerMembersPanel recipients={users} version={removals} />
      <InvitesPanel />
      <CapabilitiesPanel />
    </div>
  );
}
