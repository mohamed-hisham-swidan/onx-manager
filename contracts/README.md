# Repository Contracts

| File | Enforcement | Runtime authority |
|---|---|---|
| [`permissions.yaml`](permissions.yaml) | `scripts/check-route-contract` matches 230 HTTP method/path pairs and one WebSocket route against the live FastAPI inventory and dependency shape. | FastAPI routers, dependencies, auth middleware and WebSocket handlers. Behavioral tests cover inline, middleware, server-scoped and WebSocket authorization separately. |
| [`events.yaml`](events.yaml) | The backend realtime suite checks that the six operation event models retain the fields listed here. This is not a runtime validator, a general event catalog, or a WebSocket wire schema. | Operations domain event models, WebSocket projection and the [realtime API](../docs/API.md#websocket-protocol). |

Retired `api.yaml`, `config.schema.json` and `plugin.yaml`: no runtime, build, CI script or installer consumed them. The API and error handlers own response behavior; backend settings and request schemas own accepted configuration. The inactive ONX SDK had no product loader; [Minecraft Marketplace add-ons](../docs/architecture/plugins-and-marketplace.md) are separate.
