# Dewey GUI Guide

For S3 file version controls and protection requests, see [Storage and revision operations](storage-revisions.md). Main navigation is **Library**, **S3 Browser**, **Sets**, **Sharing** and **Literature**. Writable principals see **Add**; administrators see **Admin**. The day deployment uses shared Login. Management remains on approved-network ingress; outside recipients use the configured fetch, authentication and isolated content surfaces.

## Roles And Record Capabilities

Roles remain `READ_ONLY`, `READ_WRITE` and `ADMIN`. The configured identity service supplies roles; an email domain is not an entitlement. Metadata visibility, download, editing and delegation are separate record capabilities. Controls use returned capabilities, and the server enforces them on every operation.

A share manager is the creator/owner or an authorized administrator. A recipient may consume the current grant without independently having the artifact ACL or S3 permission. Recipient-only identities cannot use management APIs. Registration grants no automatic organization membership or access to unrelated records.

## Library, Records And Sets

| Page | Path | Purpose |
| --- | --- | --- |
| Library | `/ui`, `/search` | Search and page authorized records, open a persisted EUID and use metadata filters |
| Record | `/records/<euid>` | Inspect metadata, storage and activity; perform permitted actions |
| Sets | `/sets` | Create and inspect explicit artifact selections; add/remove permitted members |
| Add | `/add`, `/artifacts` | Register an object, prefix, URL reference or set; use supported upload controls |
| S3 Browser | `/storage` | Browse configured locations and register selected storage references |

Prefix registration records a prefix identity without enumerating every child. Metadata visibility does not itself grant download permission. Archiving a registration, removing a member or revoking a share does not delete S3 bytes. The earlier `/artifacts/euid/<euid>` entry opens the same Record page. These examples use an offline test account and empty synthetic API responses. They show the [Library](assets/dashboard.png), [Add form](assets/artifacts-workflow.png), [Literature search](assets/literature-search-save.png) and [filtered Library](assets/unified-search-results.png). The examples demonstrate navigation only.

## Create And Edit A Share

Open a registered Object, Prefix or Set and choose **Share**. Review:

- Name and purpose.
- **Named recipients** can include external users. **Verified staff on the trusted network** requires a verified address in the configured staff domain and trusted ingress.
- Choose a deadline. External, public and subdomain audiences default to 14 days with a 365-day maximum. Only a verified original creator from an exact domain in `share.internal_domains` sharing exclusively with exact internal recipients or exact internal domains can use indefinite access. Such shares default to no expiry.
- **File downloads** or **WWW report**, with an HTML entrypoint and bundle root for WWW.
- Share-wide include/exclude patterns and explicit email/domain grants, including optional target/path restrictions and grant deadlines.

An intended internal or external email may have a pending grant before registration. Grant creation does not manufacture a verified identity. Domain grants are deliberate predicates, not organization enrollment. Prefix shares include future matching descendants. Patterns are case-sensitive; `*` stays within a segment, `**` crosses segments, and exclusions win.

**Personal download links.** In the artifact search results, select files, supply the access duration in hours and choose **Generate Links**. On an artifact set, choose the set, specify the duration in days and choose **Create download link**. The current verified account receives access. Use **Sharing** to invite another person. The direct **Download** action opens the authenticated gateway using the current policy revision and activation generation. After a policy change or revival, reopen the share to get a fresh access package. A copied URL alone grants no access.

The selection preview is bounded. An incomplete preview is not a complete inventory. Use **Sharing** (`/shares`) to reopen a managed share. Editing can replace recipients, deadlines, targets and filters while retaining its EUID. The client submits the reviewed `policy_revision`; a conflict requires reloading and reviewing current state. Expired/revoked shares cannot be reactivated by editing. Revoke a share to remove all access rather than publishing an empty active share.

Invitations are explicit actions after a grant exists. Accepted submission, failed submission and uncertain submission have different receipts. Submission acceptance does not prove mailbox delivery; do not blindly resend a pending or uncertain operation.

## Canonical Links And Friendly Aliases

Copy `/fetch/<share-euid>` as the durable URL. A single object resolves at the root; one prefix retains relative paths; multiple roots use `<target-euid>/<relative-path>` below the share.

Alias controls claim a global lowercase ASCII slug of 3–63 letters, digits and hyphens with alphanumeric ends. Invalid/reserved names and collisions fail. Retiring an alias leaves a permanent tombstone; it cannot be reassigned. EUID and slug links use the same current policy. Existing `/shares/<share-euid>` links redirect public/recipient-only callers to fetch; management detail remains private.

## Recipient Downloads And WWW Reports

An unauthenticated browser follows Login and returns to the exact shared path. An authenticated person without a current grant receives a denial. Registered access is limited to verified staff on the trusted network.

The file page offers individual files, a paginated manifest and **Download all as TAR**. A page states whether more pages follow. TAR is uncompressed and starts only after complete inventory; an interrupted archive restarts. The CLI supports conditional per-file resume and partial-failure receipts. Raw S3 presign issuance is not a managed-share option.

For MultiQC and other HTML reports, share the containing prefix and permitted sidecars, choose WWW, and declare the exact HTML entrypoint/bundle root. Open `/fetch/<share-euid-or-slug>/multiqc.html` in a normal tab. The wrapper establishes an isolated per-context host; CSS, JavaScript, images and data are authorized there. Report scripts cannot use the application's cookies or APIs as the user. Client-generated report exports, including MultiQC image downloads, are supported; network form submission remains blocked.

Revocation applies to subsequent requests, sidecars and TAR members. An already admitted individual response may finish. Previously downloaded bytes cannot be recalled.

## Personal Credentials

Recipients use `/recipient/account` to create and revoke their own read-only credentials. Lifetime is 1–365 days even for indefinite shares. Copy the token once into a private file; never add it to a durable link. Each request evaluates current identity and share rights. Management Account (`/account`) provides corresponding controls within the caller's authorized role.

See [How-tos](how-tos.md#use-curl-wget-and-the-cli) for the CLI's explicit HTTPS origin and private token-file configuration.

## Rebind And Sharing Reports

On an editable S3 record, **Rebind artifact location** requires the reviewed location revision, destination URI, optional object version and a reason. Dewey requires qualified equivalence evidence and rejects mismatches, identity collisions or stale revisions. Artifact/share identities and paths remain; no storage bytes are copied, moved or deleted.

Sharing reports expose owner-authorized lifecycle inventory, date/status/audience/type filters, age and last access, recipients/viewers, request and archive outcomes, and server bytes. Administrators may select a wider population. Full inventory export walks a frozen observation time/digest; inventory drift requires a fresh export. Duration statistics use exact native creation-to-deadline timestamps, so small clock differences may cross an exact day boundary.

Known-share resolution denials are audited without returning target metadata. Unknown/retired identifiers do not invent share relationships. Historical missing events are not reconstructed. Server completion and browser-generated export creation do not prove that a recipient saved bytes to disk.

## Literature, Operations And Embedded TapDB

Literature (`/literature`) retains PubMed search and saved-reference workflows. `/ui/observability`, `/ui/anomalies` and `/admin` require Dewey administrator access on the private management surface; a share grant does not admit recipients to them.

Configured deployments mount the pinned TapDB operator UI under `/tapdb`, with native object/query/DAG pages and Dewey administrator authentication. DAG v2 is at `/api/dag/v2/*` with `/api/dag/manifest`; configured dedicated DAG-reader credentials may use supported API reads. `/graph` embeds the native graph. These are management capabilities, not public recipient routes.

## S3 Browser Metadata And Local View Controls

The S3 Browser displays object size, S3 last-modified time in UTC, storage class and ETag from the existing listing response. No extra S3 requests are made for these columns. S3 modification time is separate from filesystem creation/modification time; an ETag is not necessarily an MD5 checksum. Folder rows are prefixes. A parenthesized date is the timestamp of that exact zero-byte directory marker, only when returned in the same listing page; otherwise the date is Unknown. It never represents the latest descendant or a recursive scan.

Click a column heading to sort ascending or descending across loaded rows. Filter names locally, export the currently loaded and filtered view as quoted TSV, or copy the exact S3 URI using its row icon. Load more explicitly fetches another page and retains the filter and sort; export does not fetch additional pages. A partial listing is not a full inventory. Upload permits new keys only: the backend rejects replacement and S3 completion uses a create-only condition. Deletion is prohibited for every user, including administrators.

The shared registry and console skins adapt navigation, forms, dialogs and grids to narrow screens. The S3 table fits the content width on desktop and becomes labeled stacked rows on mobile; its sort buttons and every metadata value remain available. Other wide data tables scroll inside their own panel rather than widening the page.
