"use client";

import React, { useEffect, useState } from "react";
import { CHECKBOX_CLASS } from "../ui/checkbox";
import { Button } from "../ui/Button";

type Permission = NotificationPermission | "unsupported" | "insecure";

function permissionNow(): Permission {
  if (!window.isSecureContext) return "insecure";
  return typeof Notification === "undefined" ? "unsupported" : Notification.permission;
}

const STATE: Record<Exclude<Permission, "default">, string> = {
  granted: "This browser shows them.",
  denied: "This browser blocks notifications from this site: allow them in the site's settings.",
  insecure: "Browsers only show notifications on sites served over HTTPS.",
  unsupported: "This browser cannot show notifications.",
};

/**
 * The turn notifications option. The browser is asked when a person switches it on (it ignores a
 * question nobody clicked for), and what it answered is shown: the option alone shows nothing.
 */
export const NotificationSwitch: React.FC<{
  id: string;
  checked: boolean;
  disabled: boolean;
  onChange: (checked: boolean) => void;
}> = ({ id, checked, disabled, onChange }) => {
  const [permission, setPermission] = useState<Permission | null>(null);

  useEffect(() => setPermission(permissionNow()), []);

  const ask = async () => {
    if (permissionNow() !== "default") return;
    await Notification.requestPermission();
    setPermission(permissionNow());
  };

  return (
    <div className="space-y-2">
      <label className="inline-flex cursor-pointer items-center gap-2">
        <input
          type="checkbox"
          id={id}
          data-testid={id}
          checked={checked}
          disabled={disabled}
          onChange={(event) => {
            onChange(event.target.checked);
            if (event.target.checked) void ask();
          }}
          className={CHECKBOX_CLASS}
        />
        <span className="text-xs text-foreground">{checked ? "On" : "Off"}</span>
      </label>
      {checked && permission && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-neutral-700 dark:text-neutral-300">
          <span role="status" data-testid="notification-permission">
            {permission === "default" ? "This browser has not allowed notifications yet." : STATE[permission]}
          </span>
          {permission === "default" && (
            <Button size="sm" onClick={() => void ask()}>
              Allow notifications
            </Button>
          )}
        </div>
      )}
    </div>
  );
};
