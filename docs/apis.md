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
