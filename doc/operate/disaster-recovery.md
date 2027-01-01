---
title: Disaster recovery
description: "Back up, restore, and rehearse it."
---

This runbook is the operative companion to the backup strategy in
[Production Hardening](/operate/hardening). It states what is protected, the recovery
targets, how to restore and how to go back a release, and the drill that proves those procedures:
`scripts/dr_drill.py`, which CI runs on every change.

---

## 1. Recovery Objectives & Assets

| Asset | Where it lives | Backup mechanism | Loss impact |
| :--- | :--- | :--- | :--- |
| Tenant data (sessions, traces, memories, audit) | PostgreSQL 16 | Logical `pg_dump` + managed-DB PITR | Conversation history and governance trail lost for the window |
| Uploaded files | The S3 bucket, else the `<release>-attachments` PVC (Helm) or the `attachments_data` volume (Compose), mounted at `MAJORDOME_ATTACHMENTS_DIR` | Bucket versioning or replication; else volume snapshots | Uploaded files unreadable; rows remain and point at missing bytes |
| Session workspaces (cloned repositories, work in progress) | One PVC (Kubernetes) or named volume (Docker) per session | `VolumeSnapshot`s: the chart's scheduled backup (`sandbox.snapshots.backup`), and per-session snapshots (before an idle pause with `sandboxes.snapshot_before_hibernate`, or on demand); Docker: archives in `DOCKER_SNAPSHOT_VOLUME` | The session restarts blank; the agent clones again, unpushed work is lost |
| Model credentials / user credentials | PostgreSQL, AES-256-GCM encrypted | Follows the database | **Unrecoverable without the master key** — see §6 |
| Container images & Helm chart | GHCR (`ghcr.io/misfits09/majordome-...`) | Immutable tagged artifacts + SBOM | Redeploy the last known-good tag |
| Kubernetes secrets | Cluster secret store / external vault | Vault replication / external-secrets | Reread from the vault; never only in-cluster |

**Targets.** A logical dump completes in well under a second on the reference dataset, so set
RPO from the backup schedule (hourly logical + continuous PITR on managed PostgreSQL) and RTO
from a restore of your own data (§5 shows how), plus image pull and pod readiness.

---

## 2. What Must Be Backed Up Together

A PostgreSQL dump alone is **not** a complete recovery. Restore these in order:

1. **`ENCRYPTION_MASTER_KEY`** (and `ENCRYPTION_PREVIOUS_KEYS`, `MAJORDOME_ATTACHMENT_SIGNING_KEY`)
   from the secret vault — a restored database whose ciphertext cannot be decrypted is worthless.
2. **The PostgreSQL database**.
3. **The attachment volume** captured at or before the database snapshot, so rows and blobs stay
   consistent.
4. **The exact container image tag** recorded in the release (and its SBOM), so the schema
   revision the dump expects matches the code that reads it.

---

## 3. Backup Commands

**Docker Compose.** From the folder that holds `majordome/`:

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | sh -s -- backup
```

It writes `majordome/backups/majordome-<date>.dump`; an update does the same first. Nothing deletes
these files. Copy them to another machine together with `majordome/.env`, and run the command from
`cron` for a regular backup. Uploaded files are in the `attachments_data` volume, or in your bucket.

**Kubernetes and managed databases.** Custom-format logical backup (compressible, parallel-restorable):

```bash
pg_dump --dbname="$ADMIN_DATABASE_URL" --format=custom \
  --file="/backups/majordome_$(date +%F_%H%M).dump"
```

A schema owner that is neither a superuser nor `BYPASSRLS` (common on managed databases) gets
`query would be affected by row-level security` from that command. Turn maintenance access on for the
dump:

```bash
PGOPTIONS="-c app.maintenance=on" pg_dump --enable-row-security \
  --dbname="$ADMIN_DATABASE_URL" --format=custom \
  --file="/backups/majordome_$(date +%F_%H%M).dump"
```

> [!WARNING]
> `--enable-row-security` without `app.maintenance=on` writes a dump with no tenant rows and reports
> success. Check a restored copy before you rely on it.

> [!TIP]
> Match the `pg_dump`/`pg_restore` **client major version** to the server. A newer client can
> emit session GUCs an older server rejects (for example `SET transaction_timeout = 0;` from a
> PostgreSQL 18 client against a 16 server). When the versions cannot be matched, take a
> plain-format dump and restore with `psql`, dropping only that unsupported line, as
> `scripts/dr_drill.py` does.

**Workspaces.** On Kubernetes, turn on `sandbox.snapshots.backup.enabled` (with
`sandbox.snapshots.volumeSnapshotClass` set for your CSI driver): a CronJob snapshots every session
volume on `schedule` and keeps the newest `keep` ready snapshots of each; the job fails when a snapshot does not become ready within 30 minutes. The backups of a session whose workspace is gone are all kept. With `orphanDays` over `0` they are deleted once that
many days old: those of deleted sessions, and also of idle sessions whose workspace was released
(`sandboxes.workspace_release_days`, 7 by default), for which they may be the only copy of work that was not
pushed. The job runs `sandbox.snapshots.backup.image`: mirror it for an air-gapped cluster. A session's own snapshots are listed and
restored with `GET/POST /v1/sessions/{id}/snapshots` (`…/{snapshot}/restore`). On Docker, back up the
`DOCKER_SNAPSHOT_VOLUME` volume with the session volumes (`sandbox_vol_*`).

**Going back to 0.18 or earlier on Kubernetes.** Those releases look for a session's volume under
`pvc-session-<id>` only. A workspace restored from a snapshot by a later release is in
`pvc-session-<id>-r<number>`, and a session with a long id has a volume with a digest in its name:
after a rollback these sessions start on an **empty workspace**. Nothing is deleted: the volume stays,
and the session finds it again once you upgrade. Before rolling back, list the restored ones with
`kubectl -n <sandbox namespace> get pvc -l majordome/backup-of`, and push or copy out what they hold
that is needed meanwhile.

For managed databases, also enable continuous WAL archiving / point-in-time recovery (Aurora,
Cloud SQL, Azure Flexible Server) and take a daily logical dump as the portable, provider-neutral
copy. See the storage class guidance in [Cloud Storage & CSI](/operate/cloud-storage).

---

## 4. Restore Runbook

A restore always goes into a **new** database. The one in place is kept until you drop it yourself.

### Docker Compose

```bash
curl -fsSL https://raw.githubusercontent.com/Misfits09/majordome/master/deploy/install.sh | \
  sh -s -- restore backups/majordome-20261009-020000.dump
```

It restores the file beside the current database, checks it as below, and only then stops the API,
swaps the two and starts again. If a check fails, nothing changes. The previous database stays under
the name `majordome_before_<date>`, which the command prints.

### Kubernetes and managed databases

On a new server, first create the role of `ADMIN_DATABASE_URL` and the API's role
([Provisioning](/operate/hardening#provisioning-application-roles-for-row-level-security)). Run step 1
as a superuser (`rds_superuser`, `cloudsqlsuperuser`…), step 2 as the role of `ADMIN_DATABASE_URL`.

```bash
# 1. A new database, under a name nothing uses yet, with its extension.
createdb --owner=<role of ADMIN_DATABASE_URL> majordome_20261009
psql --dbname=majordome_20261009 --command='CREATE EXTENSION vector'

# 2. The dump, without the extension, and the rights and owners of the server it came from.
pg_restore --list /backups/majordome_2026-10-09_0200.dump | grep -v ' EXTENSION ' > contents.list
pg_restore --no-owner --no-privileges --exit-on-error --use-list=contents.list \
  --dbname=majordome_20261009 /backups/majordome_2026-10-09_0200.dump

# 3. The rights of the API's role, the migrations of this release, and the checks.
kubectl exec deploy/<release>-backend -c backend -- \
  python scripts/finish_restore.py majordome_20261009
```

Step 3 takes the server, the roles and the master key from the API's own environment and changes only
the database name. It fails unless the API's role reads an organization's sessions and nobody else's,
and every stored secret opens with the configured keys. Without a running pod, run it from the image,
on a machine that reaches the server, with the three variables set:

```bash
docker run --rm --entrypoint python \
  -e DATABASE_URL -e ADMIN_DATABASE_URL -e ENCRYPTION_MASTER_KEY \
  ghcr.io/misfits09/majordome-backend:<release> scripts/finish_restore.py majordome_20261009
```

Then put the new name in `DATABASE_URL` and `ADMIN_DATABASE_URL`, restart the backend, and confirm
that `/v1/ready` returns **200** before shifting traffic. Restore the uploaded files too: point at
the same bucket, or restore the attachments volume and mount it at `MAJORDOME_ATTACHMENTS_DIR`. Keep
their backup and the database's within the same window, so that every row finds its file.

---

## 5. The Drill

The drill follows the runbook on databases of its own: dump, restore, step 3, then every migration up,
back and up again. It creates databases and a role named `majordome_drill_<random>_*`, refuses names
that exist, and drops only those at the end. It needs a PostgreSQL 16 server with pgvector, and a
superuser there, to install the `vector` extension: a throwaway container is enough.

```bash
uv run python scripts/dr_drill.py --admin-url postgresql://postgres:<password>@<host>:5432
```

```text
== 1. Backup and restore ==
  [  4740.4 ms] a database at the current schema
  [   154.5 ms] backup, 281361 bytes
  [  1188.9 ms] restore
  [  2752.4 ms] made ready for the API, and checked as its role
    organizations: 1
    sessions of the largest organization, read as the API: 1 of 1
    stored secrets: 1, of which unreadable: 0

== 2. Every migration, up, back and up again ==
  [  4463.7 ms] upgrade head
  [  3585.9 ms] downgrade base
  [  4665.2 ms] upgrade head

The drill passed.
```

It says nothing about the size of **your** data: time steps 1 to 3 of the runbook on a copy of it now
and then.

---

## 6. Secret Recovery & Rotation

Secrets are the part of recovery that backups cannot fix. The full rotation procedure lives in
[Security & Compliance](/administer/security); in the context of disaster recovery:

* **`ENCRYPTION_MASTER_KEY`** opens every secret stored in the database. Losing it permanently loses every
  encrypted credential — there is no recovery path. Restore it from the vault *before* restoring
  the database.
* A backup needs the master key that was current when it was taken. After a rotation, keep the old key
  as long as you keep the backups it sealed, and list it in `ENCRYPTION_PREVIOUS_KEYS` when you restore one.
* A backup taken up to 0.18 also needs `CREDENTIALS_ENCRYPTION_KEY`, if you had set it.
* To change the key, follow [Rotating the master key](/administer/security#a-rotating-the-master-key).
* **`MAJORDOME_ATTACHMENT_SIGNING_KEY`** only signs short-lived retrieval tokens; rotating it
  invalidates outstanding preview links and nothing else.

---

## 7. Rolling Back a Release

You can go back **one release** by deploying its image again (`helm rollback`, or
`MAJORDOME_VERSION=<release>` in the Compose `.env` and the install command). It starts on the newer
schema as long as the newer release only added to it; the schema stays as it is, and the next
upgrade goes on from there. This holds for releases after 0.20.

When the newer release also took something away, the older one refuses to start at once and says so:

```text
The database schema is at revision …, which this build does not have, and it needs code from revision … on.
```

The same goes for more than one release back, and for 0.20 and earlier. Then either stay on the newer
release, or reverse its migrations first, **with the newer image**, and deploy the older one:

```bash
# <revision>: the last file of migrations/versions/ in the release you go back to
kubectl exec deploy/<release>-backend -c backend -- \
  sh -c 'DATABASE_URL="$ADMIN_DATABASE_URL" alembic downgrade <revision>'
```

On Compose, put `docker compose exec backend` in place of `kubectl exec …`. Save the database before:
reversing a migration drops what it had added.

You can also restore the backup made before the update, with the **older** image: `finish_restore.py`
migrates to the schema of the image it runs from, and the newer one would bring you back to where you
were. On Compose, set `MAJORDOME_VERSION=<release>` in `.env` first, then `restore`, then run the
install command. Elsewhere, run step 3 of the [runbook](#4-restore-runbook) with `docker run` and the
older release's image. Releases up to 0.20 do not have that script: reverse the migrations instead.

---

## 8. Failure Playbooks

| Failure | Action |
| :--- | :--- |
| **Database unavailable, data intact** | Keep `/v1/health` (liveness) green, let `/v1/ready` return 503 so pods drain; fail over to the standby. The API reconnects by itself. |
| **Bad release** | [Roll back](#7-rolling-back-a-release). |
| **Corrupted / lost database** | Restore the latest dump into a fresh database, or PITR to just before the incident; reconcile attachments from the volume snapshot; restore secrets first. |
| **One pod loss** | Kubernetes reschedules; with two replicas or more, the PodDisruptionBudget (`minAvailable: 1`) keeps one serving while nodes are drained (one replica has none, so that its node can be drained), and session affinity returns clients to a surviving pod. |
| **Region loss** | Redeploy the Helm chart in the DR region against the restored managed database and read secrets from the replicated vault; pull the last release image tag and its SBOM from GHCR. |

---

## 9. Recovery Verification Checklist

Before returning traffic to a restored environment:

- [ ] `scripts/finish_restore.py` ended with "is ready for the API": schema, rights, isolation between
  organizations and stored secrets.
- [ ] A known member can open a session, with its turns.
- [ ] `GET /v1/ready` returns `200`; `GET /metrics` scrapes.
- [ ] An existing attachment retrieves (database row and volume blob agree).
