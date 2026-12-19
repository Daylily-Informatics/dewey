# Labcore owner API

Use only `POST /api/v2/sequencer-runs/register`. Send the unchanged v1 owner
request inside the strict v2 command, with TestEUID and matching canonical
`command_sha256` / body idempotency key / `Idempotency-Key` header. Canonical
helpers live in `dewey_service.labcore_owner_command`. New registration returns 201; identical
replay 200; conflicting run ownership 409. Authentication requires the configured
Labcore bearer, matching logical tenant, and `dewey.labcore-owner.write/v1`.

The target must already be a persisted Dewey sequencing-run artifact with the
exact Labcore producer, test/site/run, dataset and inventory evidence. Bloom's
sequencing run, OWY's pickup and Labcore's test-bound run are distinct identities.
Labcore owns its PostgreSQL run record; Dewey represents that external identity
with a typed opaque external reference and authoritative lineage.

Global native claims reserve each Labcore run across logical tenants, including
soft-deleted objects. Claim, native reference, relation, attributed receipt and
idempotency result commit together. Receipt endpoints resolve through lineage.
The runtime requires existing templates and privileges; startup does not seed.

Configure `labcore_owner.api_enabled` and the explicit `service_principals` list
in the named Dewey YAML configuration.
Each principal has `principal_id`, `bearer_token`, `tenant_euid`, and a `scopes`
list. Bearers must differ from general Dewey API credentials. Keep secrets in
protected deployment config/secret management, never Git. Missing files, malformed
configuration or enabled-without-principals fail clearly. Explicit environment
overrides are `DEWEY_LABCORE_OWNER_API_ENABLED` (exactly true or false) and
`DEWEY_LABCORE_OWNER_SERVICE_PRINCIPALS` (JSON array). Config status redacts tokens.

Requests are bounded before JSON parsing at 16 MiB, then at 50,000 expected files
and 1,024 UTF-8 bytes per relative path. Oversized bodies return 413; invalid
commands return a redacted 422. No truncation or hash rewriting occurs.

To disable registration, set `labcore_owner.api_enabled` to false in the
deployment configuration and restart Dewey. Keep the existing claims,
objects and receipts.
