# Storage and revision operations

A prefix identifies a storage coordinate. A revision identifies one recorded
manifest and its processing context. A file identifies one explicitly registered
version. A share or read reference determines how to access those bytes.
AWS retention is a separate operator request.

## Sequencing member sets

Use `POST /api/v1/prefix-revisions/{revision_euid}/member-sets/{set_euid}`
to freeze the producer's assignment of a registered file set to one row of
one S3 processing revision. The caller needs a writable tenant service
identity, edit rights to the prefix and set, and access to the files. OWY
testing credentials retain their restricted handoff. Only result-eligible
records may enter this API.

Supply the exact `dataset_revision`, `row_key`, `sheet_member_key` and
`files`. Each item names its `artifact_euid`, owner `revision` (S3 version
or native location revision), `kind`, and `scope`. Illumina reads identify
their `lane` and `pair_id`. Kinds are `read_1`, `read_2`, `aligned_bam`,
`aligned_cram` and `cram_index`. A single-library file has scope
`single_library`. A separately registered subset uses `registered_subset`
and identifies its mixed source in `subset_of` by artifact EUID and
revision. The subset must have its own identity. Never include the mixed
source itself in the selected set.

The revision and set form the operation identity. First registration returns
201 with the Dewey receipt, replay of the same declaration returns 200,
and a changed declaration returns 409. Register a fresh set for a correction
or a fresh processing revision for a new basecall. Read the recorded
assignment through `GET` on the same URL. Current access still applies.
File roles come from the immutable registration, even if further members
are later added to the general-purpose set.

```mermaid
flowchart LR
  Revision[Processing revision] -->|revision_member_set| Set[Registered set]
  Revision -->|member_assignment| Receipt[Assignment receipt]
  Receipt -->|assigned_member_set| Set
  Receipt -->|assigned_member_file| File[Versioned member file]
  Parent[Mixed source] -->|registered_subset| File
```

```mermaid
flowchart LR
    R[Registration receipt] -->|registered| V[Prefix revision]
    V -->|revision_of| P[Local or S3 prefix]
    F[Registered S3 file version] -->|version_at| L[File location]
    W[Read reference] -->|view_of| F
    S[File set] -->|artifact_set_member| F
    B[Retention request] -->|retention_member| F
```

## Activation

1. Follow [Configuration](configuration.md) to select the operator-approved
   registry and TapDB profile. Dewey keeps
   registry authorization, prefix registration and receipt creation together
   in the caller's transaction. TapDB's independent batch reader uses one
   transaction per selector and does not apply Dewey's record policy.
2. For a fresh installation, the database operator runs `dewey db registry-templates` separately for
   `--tapdb-references` and for `--repository-pack` with the release's
   `config/tapdb_templates/dewey/prefix-revision.repository-pack.json`.
   Each invocation takes an absolute `--operator-config`, an absolute
   `--attribution` file, the named `--actor` and a distinct new absolute
   `--receipt-pack` JSON path. The reference install selects canonical TapDB
   object reference versions 2.0 and 3.0 plus the opaque identifier template.
   The revision pack adds `data/prefix_revision/generic/1.0/`. Runtime
   credentials do not install templates.
3. For generated ONT data, use [dedicated OWY access](owy-prefix-access.md).
   For general registry access, bind the intended Login tenant UUID to each service credential in
   `registry_service_principals`. Each existing credential fingerprint maps to
   a subject, explicit roles and `tenant_id`. Give the reporting service
   `READ_WRITE` and consumers `READ_ONLY`. The TapDB runtime role must
   already admit that tenant. A Login membership, record policy and storage
   authority are separate decisions. Sign in again through Login after
   replacing the browser session library. Direct Cognito and broker modes
   have different callbacks.
4. Configure `local_storage_namespaces` for each allowed producer. This
   example is a declaration for a test source. Replace its values with the
   approved host, root, namespace and principal subject.

```yaml
local_storage_namespaces:
  fixture:
    host: test-host
    root: /incoming
    producer_subjects: [fixture-service-operator]
```

## Register and resolve

Use the authenticated `/api/v1` API. Register an object or prefix at
`POST /records` with an `Idempotency-Key`, `kind` and `uri`. A local
coordinate also needs `namespace`. Only a declared, tenant-scoped producer
can register that host beneath the configured root. A local object uses
`test-host:/incoming/file` and a prefix uses `test-host:/incoming/run/`.
There is no filesystem mount or local download authority. Use `kind: set`
with a name and explicit `member_euids` for a file set.

Use `POST /prefix-revisions` to publish a processing snapshot. This minimal
example uses a general registry credential. The dedicated OWY producer also
supplies the instrument, run and testing evidence in its manifest.

```json
{
  "backend": "local",
  "namespace": "fixture",
  "storage_uri": "test-host:/incoming/run/",
  "processing_context": {
    "case_id": "CASE-5",
    "purpose": "sequencing_qc",
    "platform": "ONT",
    "data_use": "testing",
    "result_input_eligible": false
  },
  "manifest": {"dataset_revision": "fixture-arrival", "members": []}
}
```

An S3 revision uses `backend: s3` and an exact S3 URI ending in a slash,
with no local namespace. Preserve the actual manifest and revision label.
An empty member list cannot supply a frozen download or protection request.
Only register the available copy after transfer. Direct arrival uses its
original revision. Registration does not imply a completed transfer or QC.

The first publication returns 201. An exact replay returns 200 and the same
receipt. Reusing the revision label under that prefix with changed evidence
returns 409. Register an explicitly distinct revision for new evidence.
If multiple historical identities occupy the coordinate, resolve the conflict
through the owner before reuse. No directory discovery or recatalog is needed.

`GET /prefix-revisions/{revision_euid}` enforces tenant and current prefix
permissions. Persist typed references to the precise owner identities.
The response has `tenant_id`, `prefix_euid`, `prefix_euid_spec_version`,
`revision_euid`, `euid_spec_version` for that revision, `receipt_euid` and
`receipt_euid_spec_version`. A receipt with multiple owners' identifiers
uses `euid_spec_versions` keyed by the exact EUID. Never derive a version
from the EUID text or a related object's declaration.

## File history and access

Register a file with its exact S3 `version_id`. Other versions of that key
receive different EUIDs. A direct read of a versioned file always selects its
registered version. A missing original stays unavailable. An older record
without version lineage needs an explicit registration of the evidenced
version before it can enter history. Never assign today's bytes to a
historical release.

Open **Version history** or use `GET /records/{euid}/versions`. Access stays
limited to visible versions. To work against a location, select a separate
policy reference with `POST /records/{euid}/read-references`, then redeem
it with `POST /read-references/{view_euid}/access`. A reference is bound to
its actor and original location. The owner checks download permission again.

| Policy | Read behavior |
| --- | --- |
| Follow (`follow`) | Serve the current version at the authorized location. |
| Warn (`warn`) | Serve current content and return `changed`, `unchanged` or `unknown` from the registered evidence. |
| Locked (`locked`) | Serve the exact registered S3 version. Stop when that identity is missing. |

Warn compares versions or already available full-object digest evidence.
A size difference demonstrates change. Matching sizes or an ETag alone
cannot prove equality. The gateway reports policy and change status on
`X-Dewey-Read-Mode` and `X-Dewey-Change-Status` where applicable. Locked
managed shares require exact S3 versions for every member. A mutable
prefix or an unresolved report bundle cannot be released as a Locked share.

## AWS protection

A Locked read never initiates AWS Object Lock. An authorized internal writer
may explicitly request retention at registration using `retention` or later at
`POST /records/{euid}/retention` with an `Idempotency-Key`. Supply
`file_euids` for the selected versions, a `mode` of `GOVERNANCE` or
`COMPLIANCE` and a timezone-aware future `retain_until`. Only explicitly
selected versions enter that request. Other versions and later writes are
unaffected. AWS must support retention at that exact object version.

The earlier import and upload endpoints have a separate
`lock_after_import` option. Setting it to `true` requests 36,500 days of
GOVERNANCE retention on the imported version. Leave it disabled when
using a read policy alone or when selecting a specific retention deadline
through the records API.

Read the operation receipt and each member outcome. A partial result leaves
the original registration in place. Resume with the original key and
selection. Changing the selection needs a new request. A registration, an
access credential, byte delivery and retention each have separate results.

A set request uses the same route with the set EUID. Only explicitly selected
members that remain visible, editable and versioned qualify. At registration,
the `member_euids` list supplies that selection.

A prefix revision freezes its own member list. Each manifest member must have
an exact `relative_key` and `version_id` for a Locked read or protection.
Use `POST /prefix-revisions/{revision_euid}/access?relative_key=sub/file`
for a recorded member. The original version remains selected when newer
content appears. Use `POST /prefix-revisions/{revision_euid}/retention` with
`mode`, `retain_until` and `Idempotency-Key` to protect the entire recorded
manifest. A revision registration can include `retention` and the same header.
The service commits the registration separately, retains each member outcome,
and skips already protected members on resume. Later additions stay outside
the request. Shared exact versions use the stronger recorded protection.
A mutable S3 prefix alone cannot carry AWS Object Lock.
