# Commercial result delivery

Atlas owns the Test decision, accepted terms, customer, designated recipient
and release authorization. Dewey issues a managed share under those terms.
The issuing service and the recipient are distinct principals.

```mermaid
flowchart LR
    D[Atlas release] -->|authorizes| A[Signed selection]
    S[Dewey result set] -->|produced_by_analysis_execution| E[Ursa execution]
    S -->|has_registration_receipt| R[Original registration]
    S -->|released_as_commercial_share| H[Managed share]
    H -->|authorized_by_atlas_release| D
    A -->|issue| H
    H -->|share_revision| V[Policy revision]
    V -->|share_revision_target| F[Selected file]
    H -->|share_event| O[HTTP or authorization outcome]
```

## Issue an authorized result

Use `POST /api/v1/atlas/commercial-deliveries`. Supply exactly one
`X-Atlas-Delivery-Authorization` and a stable `Idempotency-Key` through the
approved Atlas workload or trusted private ingress. This operation accepts
neither cookies nor a general bearer. The configured issuer grant must
already cover the tenant, Test, customer, order, command and recipient.

The single issuance schema is `atlas.commercial-result-delivery/2`. Sign the
entire request including these fields.

| Fields | Required declaration |
| --- | --- |
| `schema_version`, `tenant_id`, `euid_spec_versions` | Schema name, exact Test tenant and owner-issued identifier versions |
| `order_euid`, `test_euid`, `customer_euid`, `recipient_euid`, `recipient_email` | Original order, Test, customer and designated recipient |
| `terms_euid`, `release_euid`, `release_basis` | Accepted terms, release and either `coverage_met` or `engineering_supervisor_exception` |
| `command_id`, `execution_euid`, `artifact_set_euid`, `registration_receipt_euid` | The successful execution, original set and its receipt |
| `root_euid`, `root_revision`, `manifest_sha256` | Exact registered root and original manifest |
| `files` | One or more distinct members. Each has `artifact_euid`, `relative_path`, `revision` and `version_id`. Declare null for an unversioned file. |
| `audience`, `content_mode`, `delivery_modes` | `recipients`, `download`, `["gateway"]` |
| `read_mode` | `locked`, `warn` or `follow` |
| `expires_at` | Absolute ISO 8601 timestamp with time zone. The common policy requires a finite future expiry within 365 days for a service creator. |
| `max_accesses` | Positive integer or explicit null for no access count limit |

Retain the timestamp spelling, file order, key and signed membership on a
retry. Dewey resolves the operation with Atlas at
`POST /api/accessioning-v3/integrations/dewey/commercial-delivery-authorizations/resolve`.
The existing digest covers `operation`, `request` and `request_key` encoded
as sorted, compact UTF-8 JSON. Use `issue` for creation and `audit` with an
empty key for audit pages. A renewed authorization must bind the same request.

The execution owner must match the Test tenant. An explicitly global Dewey
record retains its declared scope. Each selected file must match both the
original registration and its current authorized catalog identity. Locked
requires an exact S3 version for each file. A revision, manifest digest or
location alone cannot select a Locked version. Follow and Warn select current
bytes under the explicit signed policy. Neither adds a later upload to the
release. An ambiguous registration or changed binding returns HTTP 409.

Keep the resulting share EUID, current policy revision and native release
references. Use the [managed sharing APIs](apis.md) for access packages,
aliases and revision-fenced revocation. A different audience, selection,
expiry, limit, read mode or reissue requires a new authorized Atlas release.
The managed share response reports `can_edit_policy=false` and
`can_revive=false` for commercial shares. Managers retain revocation,
audit and authorized recipient invitation actions. Revoking access preserves
the previous policy and delivery evidence.

## Read recipient outcomes

Use `GET /api/v1/atlas/commercial-deliveries/{share_euid}/audit` through the
approved private ingress. Supply one fresh `X-Atlas-Delivery-Authorization`
per page. Sign `operation="audit"`, `request_key=""` and the request object
with exactly `share_euid`, integer `limit` (1 through 100, default 100) and
`continuation_token`. Omit the first token from the URL and sign it as null.
The resolver checks the digest and the existing Test grant. Dewey checks
that the signed release owns the requested share.

HTTP 200 returns `share_euid`, `euid_spec_version`, `items`,
`continuation_token` and `incomplete`. Use the returned token until null,
including pages with no visible items. Each item includes the native event
`euid`, `euid_spec_version`, `tenant_id` (null for an explicitly global row),
`created_at`, `actor_email`, `actor_email_verified`, `actor_service`,
`policy_revision`, `event_type`, `decision` and `details`. Retain the
event's own revision and scope. An event from an earlier policy cannot
confirm activity under a later one.

| Event type | Decision | Evidence |
| --- | --- | --- |
| `authorization` | `deny` | Denial during resolution, file authorization or grant admission. Only a matching verified human can be identified. |
| `recipient_signin_failed` | `deny` | A failed broker attempt bound to the exact share or an unambiguous active alias. The actor is always unnamed. |
| `gateway_response_completed` | `completed` | The gateway completed the HTTP response. A HEAD request returns metadata and HTTP 206 returns a range. |
| `gateway_disconnect_or_failure` | `unknown` | Streaming was interrupted or the source failed to close. |
| `gateway_setup_failed` | `failed` | The gateway failed before sending the response body. |
| `gateway_condition_result` | `not_modified` | HTTP 304 without a body. |
| `archive_completed` | `completed` | A completed archive GET or metadata-only HEAD response. |
| `archive_interrupted` | `unknown` | The archive stream was interrupted or the source failed to close. |

For a named event, `actor_service` is false, `actor_email_verified` is true
and `actor_email` matches the designated recipient. The only fields allowed
in `details` are the recorded `method`, `status_code`, `read_mode`,
`change_status`, `response_completion_observed`, `download_completion_observed`,
`server_bytes_sent` and `archive_members_completed`. A share-level failure has
`actor_email=null`, `actor_email_verified=false` and `details={}`. The
projection omits credentials, attempted addresses, paths and error text.
HTTP completion never establishes a buyer save or a named confirmation.
Keep those decisions separate from gateway and archive activity.

A missing or mixed credential returns HTTP 401. A denied caller, release or
Test grant returns HTTP 403. An unknown share returns HTTP 404, an invalid
cursor or conflicting event scope returns HTTP 409, and an archived share
returns HTTP 410. Invalid pagination bounds return HTTP 422. Invalid or
unavailable issuer configuration or resolution returns HTTP 503.
