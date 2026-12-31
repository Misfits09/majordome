---
title: Groups and provisioning
description: "Give roles and teams from the groups of Okta or Entra ID, and let it add and deactivate people (SCIM)."
---

With a company identity provider, two things can come from it rather than be kept by hand:

- **Groups** give people their role and teams, by a table you edit.
- **Provisioning (SCIM 2.0)** adds people, pushes groups, and ends the access of someone who leaves, without waiting for an administrator.

Each works without the other, and nothing changes until you set one up. Both are in **Settings → Members & teams → Identity provider**, for administrators, and both need PostgreSQL.

## What groups give

Under **What groups give**, name a group and choose what it gives: a role in the organization, or a place in a [team](/administer/organization#teams) as a member or team administrator. Give a group several lines to give several things.

- The name is compared exactly, capitals included. Names Majordome has already met are suggested.
- Someone in several groups gets the highest role any of them gives, and all the teams. Someone whose groups give no role is a *Member*.
- A change to the table applies at once. A change of someone's groups applies at their next sign-in, or at once when the provider pushes groups with SCIM.
- Only an owner can map the *Owner* role. No other group ever makes an owner.
- The last owner and the last administrator keep their role, whatever their groups say. So do the people of `INITIAL_ADMIN_EMAIL` and `ADMIN_EMAILS`, who stay administrators.

### Who follows their groups

People who join through the provider once the table has a line. Their row on the **Members** tab says **Role by groups**, and the places a group gave them say **Group** in the team.

Everybody else was put in their role by hand and keeps it: the members you had before, and people who came by an invitation. To hand one of them over, use **Let their groups decide** on their row. Their groups must be known: someone who has not signed in through the provider since the table has a line does so first. For an owner, or where the groups would make one, only an owner can.

Setting someone's role by hand takes them out of their groups' hands again: groups then change neither their role nor their teams. A team someone was put in by hand is never taken away by a group, and a place given by a group is changed only in the provider.

### Where groups are read

From the `groups` claim of the ID token, at each sign-in. For another claim, set `OIDC_GROUPS_CLAIM` (Helm: `auth.oidc.groupsClaim`). Some providers send it only when asked: add their scope to `OIDC_SCOPES` (Helm: `auth.oidc.scopes`), for example `openid email profile groups`.

A sign-in without the claim means *no groups*. For a person provisioned with SCIM, a group the provider pushes counts only from there, so an old sign-in never brings back a group they left.

## Provisioning with SCIM

1. In **Provisioning (SCIM)**, copy the **Base URL**: `https://<your-majordome-domain>/v1/scim/v2`. The provider must be able to reach it.
2. An owner creates a token. It is shown once, and stored only as a hash.
3. Paste both in the provider (below).

A token opens the SCIM address of its own organization and nothing else. It does not expire: to change it, create a second one, paste it, then revoke the first. Any administrator can revoke a token, which refuses the provider at once. The people it provisioned stay as they are. An organization keeps at most five.

A token stops working when the owner who created it is removed, deactivated by the provider or no longer an owner, since they know it. Majordome says so when an administrator does it; another owner then creates a new one, best before the first leaves.

### What the provider's changes do

| In the provider | In Majordome |
| :--- | :--- |
| Assigns a person | They enter at their first sign-in with that address, without an invitation. One you sent them still decides their role. Someone who is already a member stays as they are, and shows **Identity provider** on their row. |
| Changes a group, or its members | The roles and teams of the people who follow their groups change at once. |
| Deactivates or deletes a person | They are removed, exactly as an administrator [removes a member](/administer/organization#removing-a-member): their sign-ins, tokens, keys, linked accounts and runners stop within 15 seconds, their missions are paused, open invitations to their address are withdrawn, and they cannot sign in to the organization. |
| Activates them again | They have their role and teams again. What was revoked stays revoked: they make new tokens, connect their accounts again and switch their missions back on. Agents opened to them by name are opened again by hand. |

- **The last owner and the last administrator** cannot be deactivated: the provider gets an error. Make somebody else an owner first.
- **Someone an administrator removed** is not brought back by the provider, which gets an error too, even when the provider had deactivated them first: only an [invitation](/administer/organization#members-teams) lets them back.
- **Several organizations** on one server: people enter the one their sign-in [leads to](/administer/sso#several-organizations) (the `org_id` claim, their domain, else the default organization), so that is the one to provision. Being provisioned in another does not lead them there: use the claim or an invitation link.
- **Other organizations** on the same server are untouched: the person keeps their membership and role there. They only have to sign in again.
- **An address proves nothing by itself.** Provisioning one never touches an account that is not a member's, and gives nobody access until they sign in with an address the provider [verified](/administer/sso#verified-addresses).
- Names sent by the provider are kept with its record. They do not rename a person's account.

Every change is in the audit log, under the name `scim`.

## Okta

**Groups at sign-in.** In the OpenID Connect application, **Sign On → OpenID Connect ID Token**, set a **Groups claim filter**: name `groups`, *Matches regex*, and an expression for the groups that matter, such as `majordome-.*`. The table then takes the groups' names.

**Provisioning.** Okta provisions through an application with SCIM; if your sign-in application has no **Provisioning** tab, add a *SCIM 2.0 Test App (OAuth Bearer Token)*, or an application of your own with SCIM provisioning, beside it.

| Okta field | Value |
| :--- | :--- |
| SCIM connector base URL | the **Base URL** |
| Unique identifier field for users | `userName` |
| Supported provisioning actions | Push New Users, Push Profile Updates, Push Groups |
| Authentication mode | HTTP Header, with the token |

Then, in **Provisioning → To App**, enable *Create Users*, *Update User Attributes* and *Deactivate Users*, assign people, and choose the groups to send under **Push Groups**.

## Microsoft Entra ID

**Groups at sign-in.** In the app registration, **Token configuration → Add groups claim**, choose *Groups assigned to the application* for the ID token. Entra ID sends each group's **Object ID**, so that is what the table takes, unless you choose to emit names (`sAMAccountName` or cloud-only group names).

A person in more than 200 groups gets no list at all from Entra ID. Majordome then keeps what their last known groups gave. *Groups assigned to the application* avoids it, and so does provisioning.

Entra ID never says that an address is verified: see [Verified addresses](/administer/sso#verified-addresses).

**Provisioning.** In the enterprise application, **Provisioning**, mode *Automatic*:

| Entra ID field | Value |
| :--- | :--- |
| Tenant URL | the **Base URL** |
| Secret token | the token |

Press **Test connection**, assign people and groups under **Users and groups**, and start provisioning. Entra ID sends changes about every 40 minutes; **Provision on demand** sends one at once.

A pushed group is known by its name and by its external ID, which is the Object ID by default: the table takes either, so lines written for the claim still work. In the user mappings, `userName` is the user principal name. When people sign in with another address, keep `mail` mapped to `emails[type eq "work"].value`: either one finds the person.

## Any other provider

The SCIM service has `Users`, `Groups`, `ServiceProviderConfig` and `ResourceTypes`, with create, read, replace, `PATCH` and delete, and pages of at most 200. Filters are `attribute eq "value"`, joined by `and`: `userName`, `externalId`, `id`, `displayName`, `emails.value` and `active` for people. It keeps `userName`, `externalId`, `name`, `displayName`, one e-mail address and `active`, and leaves out anything else it is sent. Bulk requests, sorting, passwords and ETags are not supported. The [REST reference](/api/rest) lists the routes, and those of the table and tokens.
