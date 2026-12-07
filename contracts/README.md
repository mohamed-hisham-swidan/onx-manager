# Repository Contracts

Only `permissions.yaml` is checked by CI. The other files are legacy or descriptive specifications, not runtime validators or supported integration contracts. Implementation and behavioral tests take precedence where they differ.

| File | Current status | Runtime authority |
|---|---|---|
| [`permissions.yaml`](permissions.yaml) | `scripts/check-route-contract` compares the live FastAPI inventory and route dependency shape (218 HTTP method/path pairs and one WebSocket). It does not validate inline, middleware, server-scoped, or WebSocket authorization behavior. | FastAPI routers and dependencies, auth middleware, and WebSocket handlers. |
| [`api.yaml`](api.yaml) | Descriptive response/auth conventions; not used to validate the API. | FastAPI routers, request/response schemas and the error handlers; see the [API reference](../docs/API.md). |
| [`config.schema.json`](config.schema.json) | Legacy server configuration shape; not used by application settings or server creation. | Backend settings and the schemas and handlers that accept configuration. |
| [`events.yaml`](events.yaml) | Legacy event catalog; not used to validate event publication or delivery. | Domain event definitions and the in-process event bus; see [Architecture](../docs/architecture/ARCHITECTURE.md). |
| [`plugin.yaml`](plugin.yaml) | Legacy ONX SDK manifest and lifecycle description; no active loader gate consumes it. | None for this specification. Minecraft add-ons are a separate [Marketplace](../docs/architecture/plugins-and-marketplace.md) domain. |

Wave 3 will assign ownership and retain, replace, or retire the unenforced specifications based on actual consumers. That cleanup and the [offline docs-only PR gate](../docs/testing.md#quality-gates) are planned, not shipped. The existing route inventory check remains in place; changes to authorization still need behavioral tests.
