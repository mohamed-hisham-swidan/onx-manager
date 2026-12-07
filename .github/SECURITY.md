# Security Policy

## Supported Versions

Only the latest `0.1.x` release series receives security updates.

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |
| < 0.1.0 | :x:                |

## Reporting a Vulnerability

Please do not report security vulnerabilities through public GitHub issues.

Instead, report them privately using [GitHub Private Vulnerability Reporting](https://github.com/mohamed-hisham-swidan/onx-manager/security/advisories/new) (via the Security → Advisories → Report a vulnerability tab in this repository).

### What to Expect (Triage SLA)

- Acknowledgment: Within 3–5 business days (best-effort; this is a solo-maintained open-source project).
- Updates & Remediation: Confirmed vulnerabilities are prioritized based on severity. You will receive status updates through the private advisory thread until a fix is released and coordinated disclosure is agreed upon.

## Security Architecture Reference

See [Security Architecture](../docs/architecture/SECURITY.md) for authentication, runtime RBAC, file sandboxing, encryption and container boundaries. The [contract inventory](../contracts/README.md) records route and dependency shape; authorization is enforced by the application, not by that inventory. Before entering credentials remotely, follow [protected ingress](../docs/DEPLOYMENT.md#remote-panel-ingress) and review the [DooD socket warning](../docs/DEPLOYMENT.md#option-2-docker-compose-with-dood).
