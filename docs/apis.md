# Dewey API map

Use the deployment's HTTPS origin. A caller needs both the appropriate
credential and permission on the target. The [client walkthrough](how-tos.md)
uses the same registry and delivery endpoints as the browser.

| Action | Method and path | Result |
| --- | --- | --- |
| Register an object, prefix or set | `POST /api/v1/records` | Record identity. Send `Idempotency-Key`. |
| Read a record | `GET /api/v1/records/{euid}` | Authorized record projection. |
| Inspect versions | `GET /api/v1/records/{euid}/versions` | Visible versions for that file. |
| Register a snapshot | `POST /api/v1/prefix-revisions` | Revision and receipt identities. |
| Read a snapshot | `GET /api/v1/prefix-revisions/{revision_euid}` | Registered evidence for the revision. |
| Determine sharing defaults | `GET /api/v1/registry/share-expiry-policy` | Creator verification and exact internal audience domains for a new share. |
| Grant access | `POST /api/v1/records/{euid}/shares` | Share identifier, grants and deadline. Send `Idempotency-Key`. |
| Read or edit a share | `GET` or `PATCH /api/v1/registry/shares/{euid}` | Managers receive the original creator's `expiry_policy`. Edits bind the current policy revision. |
| Fetch a shared item | `GET /fetch/{share_euid}` | Authorized bytes or a collection response, depending on target and requested format. |
| Receive producer results | `POST /api/v1/analysis-results/register` | Terminal registration and original manifest receipt. |

A record identifier and a share identifier refer to different objects.
Pass identifiers exactly as issued. A typed external reference includes
its owning service, tenant scope and declared identifier specification.
Never infer a service or template from the identifier's spelling.

See the [registry handlers](../dewey_service/registry_api.py),
[request identity middleware](../dewey_service/registry_access.py),
[managed sharing contract](sharing.md), [storage reference](storage-revisions.md)
[producer registration](analysis-registration.md), [Atlas delivery](atlas-commercial-delivery.md),
[Labcore owner registration](labcore_owner_api.md) and [run events](sequencer_run_registration.md#events).

## Which individual resource operations are available?

These resource routes complement the record API. The caller needs the applicable
tenant and object permissions. Follow the installed schema for payloads,
idempotency keys and state transitions.

| Work | Operations |
| --- | --- |
| Inspect health and discovery | `GET /healthz`, `GET /readyz`, `GET /health`, `GET /obs_services`, `GET /obs_documentation`, `GET /api_health`, `GET /endpoint_health`, `GET /db_health`, `GET /my_health`, `GET /auth_health`. See [discovery](becoming_a_discoverable_service.md). |
| Start or complete browser sign-in | `GET /login`, `GET /auth/login`, `GET /auth/callback` |
| Find and save literature | `POST /api/v1/literature/search`, `POST /api/v1/literature/save`, `GET /api/v1/literature/saves/mine`, `PATCH /api/v1/literature/saves/{literature_save_euid}` |
| Query and export results | `POST /api/search/v2/query`, `POST /api/search/v2/export` |
| Register and inspect artifacts | `GET` and `POST /api/v1/artifacts`, `GET /api/v1/artifacts/{artifact_euid}`, `POST /api/v1/artifacts/import`, `POST /api/v1/artifact-prefixes` |
| Start and complete an upload | `POST /api/v1/artifacts/upload-sessions`, `POST /api/v1/artifacts/upload-sessions/{upload_token}/complete` |
| Verify storage and request protection | `POST /api/v1/artifacts/{artifact_euid}/storage/verify`, `POST /api/v1/artifacts/{artifact_euid}/storage/lock` |
| Manage sets and membership | `GET` and `POST /api/v1/artifact-sets`, `GET /api/v1/artifact-sets/{artifact_set_euid}`, `POST /api/v1/artifact-sets/{artifact_set_euid}/members`, `DELETE /api/v1/artifact-sets/{artifact_set_euid}/members/{artifact_euid}` |
| Resolve a target | `POST /api/v1/resolve/artifact`, `POST /api/v1/resolve/artifact-set` |
| Manage and audit access | `GET /api/v1/artifacts/{artifact_euid}/shares`, `POST /api/v1/shares`, `GET /api/v1/shares/{share_euid}`, `POST /api/v1/shares/{share_euid}/access-package`, `POST /api/v1/shares/{share_euid}/revoke`, `GET /api/v1/shares/{share_euid}/audit` |
| Connect an external record | `POST /api/v1/external-objects`, `POST /api/v1/external-object-relations`, `GET /api/v1/{target_type}/{target_euid}/external-object-relations` |
