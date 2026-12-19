# Dewey access administration

Personal API tokens can be requested for 1–365 days, with a default of 30. A user with write access can select READ_WRITE. A token cannot exceed its issuer's role, current identity grant deadline, or recipient-only restrictions. Recipient credentials remain READ_ONLY. Token values are displayed once; global inventories never return token hashes or secrets. Existing tokens keep their recorded expiry.

The administrator page at `/admin` has global Users, Tokens and Shares views with server-side pagination. Users are identities recorded in Dewey browser bindings or issued tokens, with token/share activity counts. Shared Login remains the authoritative identity directory. These views include other owners' records only for the ADMIN role. The normal account and recipient pages retain their own-account behavior.

Tokens show issuer, assigned roles, issue/expiry/status, request count and last use. Usage opens a paginated request history: timestamp, HTTP method, route template and response status. The Revoke action uses the existing individual-token endpoint and server permission check. Local revocation is effective even if upstream identity revocation subsequently fails; such a failure remains explicit. Issuance and revocation add typed operational audit events.

Shares show owner, status, expiry, audit-event count and last event. Their detail page provides existing audit activity, recipient-grant revocation and whole-share revocation with the current policy revision. Revocation does not recall bytes already delivered. Share events from personal-token requests additionally link to their issuing token through typed lineage.

The paginated global inventory API is `/api/v1/registry/admin/access/users` (or `tokens`, `shares`, `usage` as the final route segment). It accepts page and page_size, and usage selects a token with euid. Every inventory request independently requires ADMIN. Token request history uses the existing operational storage-operation template, with `token_request` lineage from the token; share-event attribution uses `token_share_event` lineage. No app-specific table, raw object-reference relationship or fabricated EUID is introduced.

Usage coverage starts when request auditing is deployed. Earlier requests are not fabricated or retroactively attributed. Counts represent authenticated HTTP requests with recorded response status, not complete downloads or scientific acceptance. Existing share activity remains available. Unrecognized/revoked tokens rejected during authentication cannot be attributed as an authenticated request. Current request auditing covers returned HTTP responses; uncaught server/transport exceptions have the owning service logs rather than a fabricated response status.

## Effective lifetime

The issuer and identity provider must support the requested lifetime.
The current provider grant may expire before the requested date, even when
the requested duration is within Dewey's limit. Signing in again can establish
a fresh provider grant. Existing grants retain their recorded deadlines.
