"""Offline project and exchange inspection for SUB-865 and SUB-1012. See docs/notebook.md."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "python"))

from synth_code.notebook_evidence import EvidenceError, EvidenceStore
from synth_code.notebook_package import PackageValidationError, validate_package
from synth_code.notebook_project import NotebookProject, ProjectError

__all__ = ["main"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline research notebook")
    commands = parser.add_subparsers(dest="operation", required=True)
    create = commands.add_parser("init", help="Create a new notebook directory")
    create.add_argument("directory", type=Path)
    create.add_argument("--title", required=True)
    inspect = commands.add_parser("inspect", help="Read a local project summary")
    inspect.add_argument("directory", type=Path)
    validate = commands.add_parser("validate", help="Check an offline package and its inventory")
    validate.add_argument("directory", type=Path)
    migrate = commands.add_parser("migrate", help="Upgrade a reviewed v0 or v1 project")
    migrate.add_argument("directory", type=Path)
    migrate.add_argument("--revision", required=True)
    pin = commands.add_parser("pin", help="Pin evidence to a saved block")
    pin.add_argument("directory", type=Path)
    for name in ("revision", "block", "source", "locator", "author", "method", "outcome"):
        pin.add_argument("--" + name, required=True)
    pin.add_argument("--kind", choices=("informal", "formal", "experiment"), default="informal")
    pin.add_argument(
        "--relation", choices=("supporting", "contrary", "failed"), default="supporting"
    )
    pin.add_argument("--input", action="append", default=[])
    evidence = commands.add_parser("evidence", help="Check one immutable evidence revision")
    evidence.add_argument("directory", type=Path)
    evidence.add_argument("--revision", required=True)
    args = parser.parse_args()
    try:
        if args.operation in ("pin", "evidence"):
            store = EvidenceStore(NotebookProject.open(args.directory))
            if args.operation == "pin":
                selected = store.promote(
                    args.block,
                    source_path=args.source,
                    locator=args.locator,
                    author=args.author,
                    kind=args.kind,
                    outcome=args.outcome,
                    relation=args.relation,
                    method=args.method,
                    inputs=args.input,
                    expected_project_revision=args.revision,
                )
            else:
                selected = next(
                    (pin for pin in store.pins() if pin.revision == args.revision), None
                )
                if selected is None:
                    raise EvidenceError("missing evidence")
            report = {
                "kind": "evidence",
                "evidence_id": selected.evidence_id,
                "block_id": selected.block_id,
                "revision": selected.revision,
                "source_digest": selected.source_digest,
                "status": store.status(selected),
            }
        elif args.operation == "validate":
            package = validate_package(args.directory)
            report = {
                "kind": "package",
                "project_id": package.project_id,
                "revision": package.revision,
                "claims": len(package.claim_ids),
                "artifacts": len(package.artifact_ids),
                "omissions": len(package.omitted_ids),
            }
        else:
            if args.operation == "init":
                # Never convert an existing working folder or selected package in place.
                if not args.title.strip() or len(args.title) > 1024:
                    parser.error("Expected a nonempty title of up to 1024 characters")
                project = NotebookProject.create(
                    args.directory, title=args.title, new_directory=True
                )
            else:
                project = NotebookProject.open(args.directory)
            if args.operation == "migrate":
                project.migrate(args.revision)
            snapshot = project.read()
            report = {
                "kind": "project",
                "schema": snapshot.schema,
                "project_id": snapshot.project_id,
                "revision": snapshot.revision,
                "pages": len(snapshot.pages),
                "blocks": sum(len(page.blocks) for page in snapshot.pages),
                "pending_drafts": len(project.draft_ids()),
            }
    except (ProjectError, PackageValidationError) as error:
        print(json.dumps({"error": error.code}), file=sys.stderr)
        return 1
    except EvidenceError:
        print(json.dumps({"error": "evidence_unavailable"}), file=sys.stderr)
        return 1
    except OSError as error:
        print(json.dumps({"error": "filesystem_error", "errno": error.errno}), file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
