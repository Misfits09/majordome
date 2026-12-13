# Security policy

Majordome runs code written by agents and keeps provider keys, so reports are very welcome.

## Report a vulnerability

Please do not open a public issue. Use either:

- **GitHub:** [report it privately](https://github.com/Misfits09/majordome/security/advisories/new);
- **e-mail:** `contact@nathp.fr`.

Say which version you run and how (Docker Compose or Kubernetes), what an attacker could do, and the steps to reproduce it. Leave real keys and other people's data out.

You will get an answer, be told what is decided, and be credited in the release notes unless you prefer not to be. Majordome is maintained by a small group, without a bug bounty or a guaranteed delay.

## Supported versions

Fixes go into the latest release only. Majordome is at 0.x: please update before you report.

## What counts

Most useful are ways to cross a boundary the platform promises:

- reading or changing another organization's data;
- leaving a sandbox, or reaching a credential from inside one;
- acting beyond one's role, or getting past an approval or a spend limit;
- reading secrets from the interface, the API, the logs or a model's context.

Known and documented, so not vulnerabilities by themselves: Docker Compose needs the host's Docker socket, which amounts to root on that machine; and the one-command trial signs anyone who reaches it in as an administrator, on `localhost` only.

How the boundaries work: [Security and compliance](https://majordome.mintlify.site/administer/security).
