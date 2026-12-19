# Share recipient notification contract

Explicit normalized email grants create durable notification intents in the same transaction as accepted share policy changes. Domain-only grants do not broadcast. Unchanged recipients and metadata-only edits create no new intent; removal and explicit re-addition create a fresh grant notification. Request-bound dispatch occurs after commit, without a scheduled worker.

Set `DAYLILY_AUTH_BROKER_SHARE_NOTIFICATION_URL` to the explicit Login HTTPS endpoint `/api/v1/dewey/share-notifications`. No endpoint is inferred. Existing `DAYLILY_AUTH_BROKER_CALLBACK_URL` supplies the registered Dewey origin, and `DAYLILY_AUTH_BROKER_SERVICE_TOKEN` authenticates Dewey. Missing configuration leaves intents pending with a visible error.

Before mail submission, the intent records current report name, deep link and expiry, then durably fences it as uncertain. Login uses the same operation identity as a second durable idempotency fence. Accepted, failed, uncertain and capture outcomes are retained and visible in the manager share detail/API. Provider acceptance does not establish inbox delivery. A crash or timeout never causes an automatic resend. Explicit resend of uncertain submissions requires reconciliation of the existing Dewey operation and Login claim/provider receipt; no automatic resend/retry endpoint is provided.

The Login operator configures the verified sender and delivery permissions for invitations and registration mail. Dewey supplies the recipients and the share URL.
