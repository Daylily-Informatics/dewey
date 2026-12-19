# Analysis results and registration receipts

Ursa owns computation and issues the execution identity. Dewey owns the registration
transaction. Atlas decides which files a recipient may receive. QEO2 owns intake.

```mermaid
flowchart LR
    S[Result set] -->|produced_by_analysis_execution| X[Typed Ursa execution reference]
    S -->|artifact_set_member| P[Catalog prefix]
    S -->|artifact_set_member| F[Registered file]
    S -->|has_registration_receipt| R[Receipt and original declaration]
    R -->|original_analysis_member| P
    R -->|original_analysis_member| F
    R -->|registration_event| E[Outbox event]
```

## Publication and recovery

Use `dewey sets analysis-registration` with an issued result set EUID or
`dewey sets registration-receipt` with its issued receipt EUID for the
corresponding authenticated reads below.

1. Use the producer credential and `POST /api/v1/analysis-results/register`.
   Declare the top-level `analysis_euid`, `command_id`, terminal `result_status`,
   exact `result_root_uri` and member `artifacts`. The native contract
   `metadata.registration_contract` is `analysis_results.v1`.
   Include `artifact_manifest_rows`, `artifact_lineage`, `entity_owner_systems`,
   `euid_spec_versions` and `euid_tenant_ids` in metadata. Include the
   execution itself in both owner maps. An explicit null tenant identifies a
   genuinely global owner. Missing declarations fail.
2. Preserve the returned receipt, event and set identities. Send the identical
   request and deterministic `Idempotency-Key` for an interrupted operation.
   The original response survives retry journal loss for registrations with
   native snapshots. Do not re-run computation. A distinct supplemental
   collection keeps its execution and uses its own registration.
3. Read `GET /api/v1/analysis-results/registrations/{receipt_euid}` to obtain
   the committed payload. The event records the producer's terminal status.
   A registered failed or canceled analysis never establishes delivery.
4. Read `GET /api/v1/records/{artifact_set_euid}/analysis-result-registration`
   with the owning producer service credential to finalize a `succeeded`,
   `failed` or `canceled` attempt. The service must still own the set and
   have current metadata access to the set and each original member for a
   failed or canceled read. Compare the recorded `result_status`, requested
   set, receipt, root, manifest, command and `execution_relationship` to the
   owning attempt. Commercial authorization and supplemental MultiQC collection
   require `succeeded`. Recording a terminal attempt grants no delivery rights. Use
   `target_object_euid`, `target_euid_spec_version` and `target_tenant_id` on
   that typed assertion. A tenant-specific release requires the exact Test
   tenant on the execution. Global file or prefix scope remains explicit.
5. Select from `original_files`, including the original root and declared
   prefixes. Each row has the same shape as a registered set member.
   `manifest` is the sorted native manifest. `metadata.artifact_manifest_rows`
   preserves the producer's declaration. The top-level owner maps describe
   Dewey identities. The metadata maps describe producer identities.
   Use the authorized [sharing contract](sharing.md) for delivery.

The set read uses `source_kind=artifact_set` for new execution assertions.
The original pre-snapshot format records an `artifact` source on the root.
Only its original receipt, event, saved member evidence and unique typed
lineage together authorize a historical projection. A missing or ambiguous
binding returns HTTP 409. Recover the missing evidence with the owner.
Dewey never substitutes current prefix contents. Current record permissions
apply even if the original caller previously had access. An annotation or
a later set addition cannot replace the original declaration.

## Reusing a result prefix

A catalog prefix names a location. Different executions can publish separate
result sets at that location. Select by set and receipt. Each set has its
own typed execution assertion. File and declared biological relationships
remain available. Existing root assertions keep their historical meaning.
Dewey does not change them to select a newer registration. Do not use a
path, a root's display metadata or a current catalog listing as release
evidence.

## Deployment sequence

Keep the compatible registration reader active until both Ursa and Atlas
accept set-scoped execution assertions. Use the [commercial delivery
procedure](atlas-commercial-delivery.md#coordinated-release) for the issuer
transition. Preserve the existing TapDB templates, issuer profile, scopes,
issued shares and prior audit records.
