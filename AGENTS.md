# Contributing to Dewey

Use the single project dependency set and the committed lockfile. Do not introduce
a secondary install set such as `.[dev]` or `[project.optional-dependencies]`.
Use isolated synthetic fixtures for tests. Keep deployment files, grants, user
records and credentials outside the repository.

Keep service operations available through documented APIs with the same permissions,
audit history and receipts for browser and automated clients. Update the relevant
[operating guide](docs/README.md) when a public contract changes.
