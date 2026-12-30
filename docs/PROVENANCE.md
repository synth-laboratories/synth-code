# Source provenance

The application reducer, store adapter, actor host, development protocol, Python
client/UI and tests were written independently in this checkout. No private
application sources, tests, prompts, credentials, settings or history were copied.
This is not represented as a formal clean-room process.

Temper is acquired directly from its public GitHub revision
`118bb6f62354301cd76e2cd7c54ce0c97058a738`:
https://github.com/nerdsane/temper/tree/118bb6f62354301cd76e2cd7c54ce0c97058a738

The retained files are temper-runtime, temper-spec, the three Order fixtures
included by temper-spec at compile time, root manifests and license files.
The root workspace membership/excludes are reduced; its original is retained as
UPSTREAM-Cargo.toml. Rust crate source bytes are unchanged. SOURCE.json records
per-file hashes, archive hash and adapted root manifest hash. Both upstream license
texts are included. Run `python3 scripts/verify_sources.py` to check these inputs.

Cargo.lock and python/uv.lock pin registry dependencies. Application source uses
Apache-2.0. docs/dependencies.json lists every registry package that Cargo.lock
pins, with its license and checksum. The license texts of those packages ship in
python/src/synth_code/THIRD_PARTY_NOTICES.txt. docs/THIRD_PARTY_NOTICES.txt keeps the
texts of earlier releases. See python/pyproject.toml for the current Synth SDK pin.
Python distributions retain their license metadata and texts. Final independent
legal, secret, dependency and public-source signoff remains required.
Candidate preparation happened in a private repository. Publication is a separate
owner-approved step; release records retain exact source and artifact identities.

Design references are public Mirror, Codex, OpenCode and Bombadil documentation
and source contracts. Owner-supplied screenshots and observed terminal
behavior also inform presentation. The activity projection and rendering were
implemented independently here; no private application source or tests are
embedded in this application.
