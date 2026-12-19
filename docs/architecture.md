# How does Dewey preserve file identity?

A registration binds a coordinate to an owner and a native record. A share
binds that record to an audience and an access policy. The registered owner,
the person managing access and the person retrieving bytes can be different.

```mermaid
flowchart LR
    P[Producer] -->|registers| R[Registry API]
    M[Manager] -->|grants access| R
    R --> O[Object or prefix]
    R --> S[Share]
    S -->|has grant| G[Recipient grant]
    S -->|selects| O
    C[Recipient] -->|authenticated fetch| F[Delivery gateway]
    F -->|current policy| S
    F -->|selected revision| B[Storage]
    F --> A[Delivery events]
```

## Who owns each decision?

| Component | Responsibility |
| --- | --- |
| Client or browser | Present an issued record identifier, caller credential and operation. Display the service response. |
| Dewey | Resolve the caller, tenant, current ACL and recipient grants. Control registration, revisions and managed delivery. |
| TapDB | Persist typed objects, audit entries, native lineage and typed references to other services. |
| Identity provider | Verify the human or service and issue the appropriate identity claims. |
| Storage | Maintain the selected objects, versions and any authorized retention. |
| Producer | Declare the execution, member manifest and terminal outcome. |

The [registry API](apis.md) owns the same operations for the GUI and an
equally authorized client. A browser session is unnecessary for the
token-based CLI. A browser-only sign-in cannot replace a producer credential.

## How do revisions and shares interact?

A set contains explicit registered members. A prefix can include future
matching descendants. A recorded prefix revision freezes the declared
manifest. A locked read of an S3 file uses its exact version. A location-based
read reference can instead follow a current location under its selected
[read policy](storage-revisions.md#file-history-and-access).

A grant permits a recipient to access the current share scope. The delivery
gateway applies current permissions for each operation. A notification,
access credential or successful registration establishes only its own
outcome. Use the [share activity](sharing.md#reports-and-storage-references)
to distinguish authorization, partial transfers and completed delivery.
