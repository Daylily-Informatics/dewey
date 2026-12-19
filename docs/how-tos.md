# Register and deliver a public example file

Use a small text file in versioned storage that the development installation
is authorized to read. Use separate manager and recipient credentials. The
following examples assume the [client is installed](../README.md) and the
operator has [configured the service](configuration.md).

## Use curl, wget and the CLI

Set `DEWEY_API_URL` to the exact HTTPS origin with no path, query, user
information or fragment. Set `DEWEY_API_TOKEN_FILE` to an absolute path
containing a single bearer token. The file must be private to its owner.
HTTP clients use `Authorization: Bearer` with that credential. Keep bearer
values out of links, examples, shell history and source control.

Use these shell variables to supply your own locations and operation keys.
`OBJECT_JSON` and `POLICY_JSON` point to private input files.
`REGISTER_KEY` and `SHARE_KEY` are distinct stable idempotency keys.
Reuse a key for an identical retry. Give a new operation its own key.

## Register a version

Replace the object URI and version with values from the storage owner.

```json
{
  "kind": "object",
  "name": "Public text example",
  "uri": "s3://example-data/public/readme.txt",
  "version_id": "<exact object version>"
}
```

```sh
dewey artifacts register --manifest "$OBJECT_JSON" --idempotency-key "$REGISTER_KEY"
```

This sends `POST /api/v1/records`. Use the returned `euid` as
`FILE_EUID` in the next operation. The registration response identifies
the selected record. It does not deliver the file.

## Grant access

The manager needs share permission on the record. Use an actual approved
recipient in place of the example address.

```json
{
  "name": "Example file delivery",
  "audience": "recipients",
  "content_mode": "download",
  "grants": [{"recipient_type": "email", "recipient": "reader@example.org"}]
}
```

```sh
dewey artifacts share "$FILE_EUID" --policy "$POLICY_JSON" --idempotency-key "$SHARE_KEY"
```

The response to `POST /api/v1/records/{euid}/shares` supplies the share
identity and effective deadline. Give the recipient the share link through
the selected channel. The original creator and the full audience determine
the [lifetime policy](sharing.md#create-or-edit-a-share).

## Retrieve the file

Use the recipient's own token file in a separate client session. Supply the
issued share identifier as `SHARE_EUID` and a new absolute file destination
as `OUTPUT_FILE`.

```sh
dewey shares fetch "$SHARE_EUID" --output "$OUTPUT_FILE"
```

For a collection, use `--recursive` with a directory instead. The CLI
retains its download state. An interrupted transfer can resume with the
same identifier and destination using `--resume`. The recipient's completion
result describes the transfer. A manager can view the corresponding delivery
events in the share's activity view.

## Prepare a development installation

In the repository shell the activation syntax is `source ./activate <deploy-name>`.
Replace the argument with the exact development deployment name. Run
`dewey --json version` to identify the checkout. Use `dewey config init`
for a new configuration. In the database settings, replace the placeholder
`/absolute/path/to/tapdb-config.yaml` with the path of the provisioned
runtime file. Review [service configuration](configuration.md) before startup.

Use `dewey db lifecycle` to identify the owning database tools. After the
operator prepares the database, use `dewey db verify-templates` to check the
bindings and `dewey runtime check` to check the service configuration.
Start the development server with `dewey server start --port 8914`.

For the isolated sharing contract fixtures, the focused test command is
`DEWEY_DEPLOYMENT_CODE=contract python -m pytest tests/test_share_management.py tests/test_share_grant_revision_envelope.py -q`.
