# Offline research exchange package v1

The offline research exchange format (v1) defines a selected revision that can
be read with the Python standard library. The directory form contains
`manifest.json` and precisely the payload paths it lists. The
[local handoff service](notebook-handoff-api.md) implements selected packaging,
retention, and derivative import. Public release identity belongs to the
repository service.

## Manifest

All fields are required. Unknown fields and repeated JSON members are refused.

| Field | Meaning |
|---|---|
| schema_version | Integer 1. Readers refuse unsupported versions without rewriting. |
| project_id | Stable identifier supplied by the local project. |
| revision | Content identity derived from the manifest and artifact digests. |
| parent_revision | Previous package revision digest, or null for a root. Parent packages can be held separately. |
| authors | Nonempty array of attributed author names. |
| rights | Author-declared license or rights text. |
| artifacts | Array of objects with id, path and sha256. The path is relative to the directory and the digest covers the original bytes. |
| claims | Array of objects with id, statement, status, required_evidence and omitted_evidence. The two evidence arrays list IDs in artifacts and omissions respectively. |
| omissions | Array of objects with id and reason. No payload is present for these IDs. |
| tool_requirements | Array of objects with name and version. These describe dependencies without installing or invoking tools. |

IDs are stable ASCII strings, up to 128 characters, beginning with a letter or
digit and using letters, digits, underscores and hyphens. Artifact, claim and
omission IDs share one namespace. Digests use 64 lowercase hexadecimal SHA-256
characters. Claim status is one of `author_statement`, `checker_receipt`
or `independent_review`. A checker receipt or review must reference at least
one available evidence artifact. A typed receipt or review is an author
assertion about the nature of the attached evidence. The validator checks the
structural contract and content identity. Independent verification of scientific
claims and authenticity of the named authors require other evidence.

To compute the revision, remove only the top-level revision field. Serialize
the remaining object using sorted keys, no insignificant whitespace, ASCII
JSON escaping (Python `ensure_ascii=True`), and no trailing newline. Hash
these ASCII bytes with SHA-256. Array order is significant. All referenced
artifact hashes are part of that canonical representation. Identical content
and manifest ordering have identical revision identities regardless of the
directory name or JSON formatting.

Required evidence must be present and digest-verified. An omitted ID cannot
satisfy required evidence. Relative paths contain visible portable components,
without empty components, dot segments, backslashes or absolute paths.
Symlinks, hard-linked files, non-regular files and unlisted entries are refused.
The root directory reader bounds manifest size at 1 MiB, artifact size at 64
MiB, aggregate artifact size at 256 MiB, directory depth at 16, and entry count
at 4096. These are v1 reader limits. Case-insensitive path collisions, reserved device
names and trailing dots are refused for portable extraction.

The format carries no machine paths, credentials, execution grants, live
session state or publication authorization fields. Native payload bytes may
themselves contain private material, including author statements, comments,
PDF metadata or credentials. The handoff export preview and content privacy inspection must examine the
selected payload before sharing. Validating the
manifest does not establish authorization or certify a package as free of
sensitive material. A consumer must preserve verified bytes in an immutable
copy and verify again before use if the materialized directory can change.
The validator never executes native content. Tests plant forbidden structured
metadata (credentials, machine paths, private-note fields, execution permissions,
live grants and publication authority) at each manifest object boundary and
confirm refusal. Unlisted neighboring files and directories are also refused.
A separate test intentionally selects a native script carrying a planted
sensitive marker and verifies that structural validation neither executes
the script nor assigns publication authority. Selected file content and
free-text manifest fields require the downstream privacy review, even when
their declared paths and digests are valid.

## Compatibility fixtures

The checked-in directories under `tests/fixtures/notebook_package/` provide
three self-authored examples. The scoped Lean source carries an explicit
assumption. The negative replication contains synthetic matched-seed outcomes.
The mixed result removes the assumption, changes trial inputs and omits a
private dependency. Constructed receipt and review records exercise the
evidence categories and carry explicit fixture provenance. They are not actual
Lean execution or experimental qualification.

The compatibility tests pin each original v1 fixture's revision digest.
A standard-library consumer runs in an isolated Python subprocess without
the Synth package or site packages. It checks canonical revision identity,
artifact hashes, inventory and evidence references and compares the results
against the reference reader. Both consumers leave the fixture bytes unchanged.
Version 1 is the initial exchange format. No pre-v1 format exists to migrate.
The future-version test introduces a new manifest field and confirms refusal
without modifying the input.

Run the validator tests from the repository root.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=python python3 -m unittest discover -s tests -p 'test_notebook_package*.py' -v
```

The reference API is `synth_code.notebook_package.validate_package(Path(...))`.
It returns an immutable `ValidatedPackage` describing the project, revision,
parent and claim, artifact and omission IDs. Failure raises
`PackageValidationError` with a stable error code.

## Pre-import portable package verifier (`evidence/*`)

Before importing or retaining an archive, `evidence/inspect_package` and
`evidence/verify_portable` (backed by `synth_code.notebook_package_inspect`)
passively inspect a ZIP archive or directory package (up to 2,000 files and
64 MiB total, optional `expected_revision`) without extracting files into the
project or executing content:

- Verifies `manifest.json` schema v1, duplicate JSON keys, canonical revision
  digest, and per-artifact SHA-256 digests.
- Refuses path traversal, symlinks, excessive depth (> 16), forbidden
  auto-execute manifest/metadata keys (`execution_permissions`, `auto_run`,
  `auto_execute`, `execute_on_open`, `execute_on_import`, `live_grants`,
  `shell_escape`, `run_on_open`), active PDF triggers (`/JavaScript`, `/JS`,
  `/Launch`, `/OpenAction`), and `\write18` / `shell-escape` TeX directives.
- Scans text payloads for host-path leaks (Unix/macOS home/volume/temp paths,
  `file://` URIs, Windows drive paths) and common credential/key markers.
