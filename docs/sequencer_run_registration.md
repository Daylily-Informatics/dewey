# Sequencer Run Registration Contract

Dewey is the canonical evidence registry for sequencer run roots and terminal analysis-result artifact sets. It records immutable pointers, observed storage facts, receipts, lineage, and broker-ready outbox events. Dewey does not prove transfer completion, crawl arbitrary workflow directories, parse QC meaning, or execute sidecar shell.

## OWY prefix snapshots

Use the [revision API](storage-revisions.md) for an observed local source,
a transferred S3 copy or direct S3 arrival. Preserve individual prefix and
revision identifiers with each owner's declared specification version.
Bloom owns attempts and laboratory relationships. An observed S3 listing
cannot stand in for a revision or a transfer receipt.

## Owner declarations

Run and analysis registration responses include `euid_spec_versions` and
`euid_tenant_ids` keyed by the exact EUID of each member, set, registration
receipt and outbox event. A null tenant explicitly denotes a global object.
A missing key is an undeclared scope. Preserve the declaring owner's
values when linking records.

For new analysis result requests, supply `metadata.euid_spec_versions` and
`metadata.euid_tenant_ids` keyed by the execution and each linked entity.
The second map carries the canonical UUID string or explicit null declared
by each owner. Dewey uses that scope for each typed reference to Ursa or
Bloom. It rejects missing declarations before starting storage processing.
Replaying a previously accepted request returns the recorded receipt unchanged.

## Run Registration

`POST /api/v1/sequencer-runs/register` registers a top-level S3 run directory plus only downstream-needed files.

Required request fields:

- `run_root_uri`: S3 prefix for the sequencer run root.
- `platform`: `ILMN`, `ONT`, `ULTIMA`, or `HYBRID_ILMN_ONT`.
- `trigger_policy`: `register_only` or `trigger_ursa`.

Optional request fields include `run_euid`, `run_xid`, `bloom_run_euid`, `atlas_order_euid`, `metadata`, `expected_files`, `expected_manifest_sha256`, and `sidecar_required`.

Dewey registers the run root as a prefix artifact. Files discovered by S3 listing are recorded as `storage_status="observed"`, not `verified`, because S3 list responses do not carry version IDs or SHA256 checksum proof. If explicit expected-file metadata is supplied, Dewey rejects missing required files and size/checksum mismatches when storage reports comparable evidence.

Selectors intentionally exclude raw image/signal/internal files such as BCL internals, image files, FAST5/POD5, and other raw signal files unless they are explicitly supplied as required downstream evidence. Prefix registration is not transfer verification.

See the [registration service](../dewey_service/services/sequencer_runs.py)
for the supported sidecar fields and catalog identifiers.

## Analysis Results

`POST /api/v1/analysis-results/register` is the Ursa terminal callback. It records pass/fail/canceled result roots and required result artifacts, including sample/library EUID/XID metadata when supplied.

Required fields:

- `analysis_euid`
- `command_id`
- `result_status`
- `result_root_uri`
- `artifacts`

Result artifacts are linked under an analysis-result artifact set. Artifacts with explicit SHA256 and version evidence are marked `verified`; otherwise they are marked `observed`.

A declared manifest directory uses `storage_kind: "prefix"` on its artifact and matching `metadata.artifact_manifest_rows` entry. Its exact analysis-relative path and S3 URI end in `/`. Dewey registers a native folder record, links it into the prefix hierarchy and terminal artifact set, includes it in the registration receipt, and attaches the same declared execution and biological lineage as a file artifact. The prefix has no object version, file size or checksum. It is registered from the explicit producer declaration without HEADing an S3 marker object, listing descendants or reading/hashing child files. Individually declared child files retain their ordinary object registration.

Ordinary artifacts use `storage_kind: "object"`; omitting that default preserves the established file-only request identity. A filename or source label never supplies an undeclared prefix kind. Registration identifies the declared folder and lineage; it does not claim a recursive content inventory.


## Idempotency

Both endpoints compute deterministic idempotency keys from canonical request JSON. If an `Idempotency-Key` header is supplied, it must match the computed key. Missing headers are accepted on these two deterministic endpoints.

## Events

Dewey persists outbox events in TapDB:

- `daylily.dewey.sequencer-run.registered.v1`
- `daylily.dewey.analysis-results.registered.v1`

Event payloads contain EUIDs, manifest hashes, command and status fields and platform hints. Keep identifying information and storage paths out of these events.


## Bloom labware 2.1 references

The canonical Bloom peer resolves exact owner receipts using the configured
native peer manifest. New sequencing run coordinates are
`data/sequencing-run/ilmn/2.1`, `data/sequencing-run/ont/2.1` and
`data/sequencing-run/ultima/2.1`; sequencers use the corresponding
`equipment/sequencer` coordinates and flowcells use `container/flowcell`.

Dewey also recognizes the curated material, tube, well, plate, rack, permanent
rack-slot, workset, QC and operation-receipt coordinates. The native receipt's
category/type/subtype/version and tenant establish the target identity. The
EUID prefix is never a type or routing rule. Cross-service connections remain
typed external-reference objects plus persisted lineage.

An explicit `reference_target` supplied by OWY includes
`kind: tapdb_object` and the returned Bloom `target_tenant_id`. Dewey's owner
resolver checks that scope and the declared business kind against the actual
owner receipt. Legacy Bloom template coordinates are not aliases for the new
catalog; unresolved historical references require deliberate reconciliation.

Atlas's retained `specimen` business role also accepts an actual
`material/sample/gdna/2.1` portion, including directly collected gDNA. The
external-object API must supply that declared role explicitly; a bare gDNA EUID
cannot choose between `sample` and `specimen` from its coordinates alone.
