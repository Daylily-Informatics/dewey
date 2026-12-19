# OWY revision access in Dewey

OWY registers a specific source or transfer revision. Bloom and Ursa can
read the revision under explicit consumer grants. These credentials do
not authorize general browsing, file download, sharing or retention.

## Credentials and scope

Configure the producer and reader maps using distinct credential fingerprints
in `owy_prefix_producers` and `owy_prefix_consumers`. Set the dedicated
`owy_prefix_tapdb_config` to its own approved absolute runtime path.
The [owner policy](../dewey_service/owy_prefix_auth.py) binds the producer,
tenant, namespace, instrument and storage prefix. A local source also needs
an explicit `local_storage_namespaces` entry with one producer, host and root.

For a NAS testing exercise, set `owy_replay_host` to the exact approved
host and `owy_replay_directory` to the name of its isolated directory
beneath `/mnt/seqdata`. The namespace identifies an exact source at
`/mnt/seqdata/<directory>/<run-type>/<exercise>/source/<instrument>`.
The grant identifies the testing run. This setting confers no
ordinary production access.

## Private API

Use a single `Authorization: Bearer` header and no query string. When
present, `X-DAYLILY-Service-ID` must match the registered caller.

| Caller | Method and path | Required scope |
| --- | --- | --- |
| `offwithyou-seqnas-xfer` | `POST /api/v1/prefix-revisions` | Authorized local or transferred prefix with its exact context and manifest. |
| `offwithyou-seqnas-xfer` | `POST /api/v1/prefix-revisions/{revision_euid}/member-handoff` | Separately enrolled producer, workset and exact revision with file groups. |
| `offwithyou-seqnas-xfer` | `POST /api/v1/external-objects` | A registered transfer and a matching typed Bloom owner reference, including its declared specification and tenant. |
| `offwithyou-seqnas-xfer` | `POST /api/v1/external-object-relations` | The transferred prefix and corresponding external object. |
| `bloom` or `ursa` | `GET /api/v1/prefix-revisions/{revision_euid}` | Same enrolled producer and tenant as the issued receipt and revision. |

Preserve local arrival and transferred storage identities separately.
Record the [revision and its receipt](storage-revisions.md#register-and-resolve)
without deriving a tenant, record type or version from the EUID.
