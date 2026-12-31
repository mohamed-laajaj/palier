# Security policy

## Reporting a vulnerability

Use GitHub Private Vulnerability Reporting on this repository:

https://github.com/mohamed-laajaj/palier/security/advisories/new

Do not open a public issue or post exploit details, secrets, or personal data in a public thread.

Include the Palier version, operating system, deployment mode (`PALIER_AUTH_MODE`, reverse proxy if any), and a minimal reproduction using synthetic data.

## Scope and trust boundaries

See [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) for execution and trust boundaries. A Palier script runs as trusted Python code without an application sandbox.

Security fixes target the latest 1.x release. No specific response or resolution time is guaranteed.
