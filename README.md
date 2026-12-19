# Dewey

Dewey registers scientific files and collections, tracks their provenance, and
grants access to specific recipients. A file identifies an object version. A
prefix names a location. A set groups issued records. Registration, an access
grant and a completed download each have their own evidence.

## What does the registry record?

```mermaid
flowchart LR
    P[Producer] -->|registers a version| R[Dewey record]
    R -->|identifies| F[File version]
    M[Manager] -->|grants access| S[Share]
    S -->|references| R
    S -->|authorizes| U[Recipient]
    U -->|requests data| G[Delivery gateway]
    G -->|records outcome| E[Transfer event]
```

## Where should I start?

| Task | Guide |
| --- | --- |
| Connect a client and register a file | [CLI and HTTP walkthrough](docs/how-tos.md) |
| Provision a deployment, identity provider and proxy | [Configuration](docs/configuration.md) |
| Integrate a producer or recipient | [API contracts](docs/apis.md) |
| Trace ownership and delivery | [Architecture](docs/architecture.md) |
| Use the Library and share editor | [Browser guide](docs/gui.md) |
| Browse all reference material | [Documentation index](docs/README.md) |

## Installation

Use Python 3.12 or later. The [dependency lock](uv.lock) selects TapDB 19.0.3,
Cognito 4.1.0, CLI Core 3.0.3 and Meridian 2.1.0. In a checkout, source the
[activation script](activate) with an explicit deployment name. It activates
a deployment-specific Conda environment. A new environment installs the
checkout as an editable package. This step leaves service configuration,
database preparation and credentials to the operator.

```sh
source "${DEWEY_CHECKOUT:?}/activate" "${DEWEY_DEPLOYMENT_CODE:?}"
dewey --help
```

Remote clients need an authorized HTTPS origin and a private bearer token
file. Running the server additionally requires prepared TapDB bindings,
storage, authentication and ingress. Example hosts under `.invalid` have no
live endpoint or staff authority.

## Integration changes since 12.0.36

The service retains versioned file access, report bundles, storage browsing,
scoped QEO source access and registration receipts. The shared Login callback
and headers now use the [Daylily contract](docs/configuration.md#identity-and-network).
Update the broker, API clients and users' mapped groups together. The former
QEO dispatch and outbox administration commands are retired. QEO owns its
intake. Dewey records [producer registration](docs/analysis-registration.md)
and provides scoped reads.

This source tree includes the application and portable contracts. It does
not include an installation, private deployment records or a public gateway.

[MIT license](LICENSE) · Copyright Daylily Informatics
