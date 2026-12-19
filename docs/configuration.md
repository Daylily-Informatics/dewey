# Configure an independent Dewey installation

## Service setup

1. Activate the checkout as described in the [README](../README.md). Set
   `XDG_CONFIG_HOME` to an absolute, operator-owned directory before using
   `dewey config init`. The command writes a starter configuration for the
   chosen deployment. An absolute `DEWEY_CONFIG` identifies a specific existing
   runtime file. Keep the generated file and its session secret private.
2. Replace example values in the [template](../dewey_service/etc/dewey-config-template.yaml).
   Supply a deployment name, an explicit AWS profile and region, storage
   coordinates and the selected identity provider. The generated development
   token is a placeholder. Remove it before assigning service credentials.
3. Use `dewey db lifecycle` to see which operations belong to TapDB. A database
   operator prepares the schema, runtime account and native templates before
   startup. Runtime credentials cannot install or upgrade the schema.
4. Supply the absolute runtime file through `database.config_path` or the
   managed `TAPDB_CONFIG_PATH` setting. Match the selected namespace, client,
   owner, target and domain to the prepared database. Install production
   registry and ownership bindings separately. The [local example](../config/tapdb-config-dewey.yaml)
   and [test registry](../tests/support/meridian) describe an isolated Z test site.
5. Configure the ingress and session values below. Use `dewey config status`
   to inspect the effective redacted settings and `dewey server start` to
   start a prepared installation.

For a site using the reserved M domain, `database.issuance_profile_path` must
point to the absolute path of the approved Meridian 2.0.0 issuance profile
JSON. Dewey compares it with the profile bound to the TapDB runtime. The
issuer supplies the authorized holder and registry policy. For Meridian
distributions that expose `MERIDIAN_M_RESERVED_HOLDER`, provision the exact
holder independently of the caller. No authorization is bundled here.

## Identity and network

| Setting | Authority |
| --- | --- |
| `auth.cognito.allowed_email_domains` | Exact permitted sign-in domains for normal accounts. Replace the reserved examples. |
| `auth.cognito.auto_provision_allowed_domains` | Domains eligible for provisioning under the identity provider's rules. |
| `registry.internal_domains` | Additional exact domains for ordinary internal registry visibility. |
| `registry.staff_domain` | One exact domain for verified staff functions on trusted ingress. Empty denies those functions. |
| `share.internal_domains` | Exact creator and audience domains eligible for indefinite access. Empty keeps shares finite. |
| `qeo_source_share_domains` | Explicit recipients by domain for new QEO source shares. Required when creating such a share. |
| `network.allowed_hosts` | Individually trusted application hosts. Include the configured management origin's host. |
| `network.allowed_domain_suffixes` | Optional DNS domains and their subdomains allowed through host and HTTPS origin checks. Use bare DNS names. Keep the isolated content origin separate. |
| `owy_replay_host` | Exact permitted host for an enrolled NAS testing replay. Ordinary producer namespaces have their own host binding. |
| `owy_replay_directory` | Single directory name below `/mnt/seqdata` reserved for those exercises. |

The HTTP application uses these settings for its own requests. The share
editor reads the creator decision and applicable domains from the server.
Login admission, registry visibility, staff functions, recipient grants
and no-expiry eligibility are independent decisions.

### Login and service clients

Configure `auth.mode` as `cognito` or `external_broker`. Register the complete
HTTPS callback with the selected provider. Direct Cognito uses
`/auth/callback`. The shared broker uses `/auth/daylily/callback`.

For a broker, set `auth.external_broker.service_id` to `dewey` and supply
`login_url`, `handoff_exchange_url`, `service_token`, `callback_url` and
`logout_url`. Configure `ca_bundle` for a private trust authority.
Recipient identity additionally uses `share_login_url`, `identity_url`,
`identity_mint_url` and `identity_revoke_url`. See the
[recipient endpoint contract](../dewey_service/cli/config_extra.py)
and [notification settings](share_notifications.md).

The shared broker maps `daylily:global-admin` and `daylily:dewey:admin` to
`ADMIN`, `daylily:internal-user` and `daylily:dewey:readwrite` to
`READ_WRITE`, and `daylily:dewey:readonly` to `READ_ONLY` in the supplied
configuration. `daylily:external-share-user` denotes read-only recipient
access. The [role mapper](../dewey_service/rbac.py) lists the service-local
groups. Keep required staff and recipient claims distinct from generic roles.

Map each general service bearer fingerprint to the exact `subject`,
`roles` and scoped `tenant_id` under `registry_service_principals`. Use
`Authorization: Bearer` for service calls. The scoped OWY contract uses
`X-DAYLILY-Service-ID` for a declared service name. Human delegation uses
`X-DAYLILY-Delegation` on its own, with no service bearer on that request.
The broker must support the same callback, header names, groups and grants.
Changing a header does not create an entitlement.

## Ingress and browser sessions

Set `share.application_origin` to the exact HTTPS origin and
`share.content_host_suffix` to a distinct domain subtree for isolated reports.
Supply `share.session_generation` and the deployment's
`application.session_secret_key`. The proxy must strip caller-supplied trust
headers, route the public listener to recipient paths only and forward requests
to the configured loopback `share.trusted_proxy_peer`. Set different private
and public ASCII secrets of at least 32 characters for `share.ingress_assertion`
and `share.public_ingress_assertion`. Configure the corresponding names with
`share.ingress_assertion_header` and `share.public_ingress_assertion_header`.
Serve the report hosts using the deployment's wildcard DNS and certificates.

The [container entrypoint](../docker/entrypoint.sh) requires
`DAYLILY_SERVICE_NAME`, `DAYLILY_ENV`, `DAYLILY_RUNTIME_CLASS`, `DEWEY_CONFIG`,
`TAPDB_CONFIG_PATH`, `HOST`, `PORT` and `OTEL_EXPORTER_OTLP_ENDPOINT`.
Pass `DEWEY_DEPLOYMENT_CODE` explicitly. Mount the private runtime files at the
declared absolute paths. An application package contains no deployment secrets.
