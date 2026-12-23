"""Build a local, allowlisted and versioned public release preview."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from .synth_econ_backend import PUBLIC_REPOSITORY
from .synth_econ_project import SHA, EconError, Project, Role, digest, encode

__all__ = [
    "approve",
    "build",
    "import_result",
    "initialize_archive",
    "manifest",
    "open_catalog",
    "release_readiness",
    "verify_archive",
]

SCHEMA = "synth.econ.release.v1"
CATALOG = "synth.econ.catalog.v1"
VERSION = re.compile(r"v[1-9][0-9]{0,5}")
FILES = {
    "explanation": "explanation.md",
    "manuscript": "paper.md",
    "model": "lean/Model.lean",
    "target": "lean/Challenge.lean",
    "solution": "lean/Solution.lean",
    "environment": "lean/environment.json",
    "witness": "example.json",
    "figure": "figure.json",
}
REQUIRED = FILES.keys() - {"witness", "figure"}
PUBLIC_FIELDS = {"id", "title", "summary", "field", "date", "version", "url", "review"}


def _public_url(value: str) -> bool:
    if type(value) is not str or len(value) > 1000:
        return False
    url = urlsplit(value)
    return (
        url.scheme == "https"
        and bool(url.hostname)
        and not url.username
        and not url.password
    )


def _line(value: object, maximum: int) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= maximum
        and value.strip() == value
        and "\n" not in value
    )


def open_catalog(path: Path) -> list[dict]:
    with path.open("rb") as stream:
        payload = stream.read(256 * 1024 + 1)
    if len(payload) > 256 * 1024:
        raise EconError("Public catalog exceeds 256 KiB")
    data = json.loads(payload)
    if (
        type(data) is not dict
        or set(data) != {"schema", "results"}
        or data["schema"] != CATALOG
        or type(data["results"]) is not list
        or len(data["results"]) > 100
    ):
        raise EconError("Invalid public catalog")
    for item in data["results"]:
        if (
            type(item) is not dict
            or set(item) != PUBLIC_FIELDS
            or not all(_line(value, 512) for value in item.values())
            or not VERSION.fullmatch(item["version"])
            or not _public_url(item["url"])
            or item["review"] != "verified"
        ):
            raise EconError("Invalid public catalog entry")
    return data["results"]


def release_readiness(project: Project) -> dict:
    state = project.read()
    checks = project.status(state)
    keys = (
        "statement",
        "replay",
        "economic",
        "mathematical",
        "didactic",
        "publication",
    )
    return {
        "schema": "synth.econ.release-readiness.v1",
        "project": state["id"],
        "revision": state["revision"],
        "reviews": {gate: checks["checks"][gate] for gate in keys},
        "open_reader_objections": checks["objections"],
        "missing_artifact_roles": sorted(
            (REQUIRED | {"attribution", "novelty"}) - state["artifacts"].keys()
        ),
        "candidate_artifacts": {
            path: state["artifacts"][role]["sha256"]
            for role, path in FILES.items()
            if role in state["artifacts"]
        },
    }


def initialize_archive(output: Path) -> dict:
    """Create the empty local archive skeleton without reading any private inputs."""
    dest = output.absolute()
    if dest.exists():
        raise EconError("Archive skeleton needs a new directory")
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".econ-archive-") as temp:
        root = Path(temp) / "archive"
        root.mkdir(mode=0o700)
        (root / "results").mkdir()
        (root / "README.md").write_text(
            "# Synth Econ Results\n\nVersioned economic theory results and reproducibility files. "
            "Verify a released version with synth-econ verify-archive. See CATALOG.md and HISTORY.md.\n",
            encoding="utf-8",
        )
        (root / "CATALOG.md").write_text(
            "# Catalog\n\nNo results released.\n", encoding="utf-8"
        )
        (root / "HISTORY.md").write_text(
            "# Release and correction history\n", encoding="utf-8"
        )
        (root / "CONTRIBUTING.md").write_text(
            "# Corrections\n\nCite the exact result version, passage and evidence. "
            "Preserve prior versions when recording a corrected result.\n",
            encoding="utf-8",
        )
        (root / "catalog.json").write_bytes(encode({"schema": CATALOG, "results": []}))
        root.rename(dest)
    return {"output": str(dest), "result_count": 0}


def manifest(
    project: Project, state: dict, roles: list[str]
) -> tuple[dict, dict[str, bytes]]:
    if len(roles) != len(set(roles)) or not REQUIRED <= set(roles) <= FILES.keys():
        raise EconError(
            "Select every required public artifact and only allowlisted roles"
        )
    if any("resolution" not in item for item in state["objections"]):
        raise EconError("Open reader objections block the release preview")
    for gate in ("statement", "replay", "economic", "mathematical", "didactic"):
        receipt = project.current(state, gate)
        if receipt is None or receipt["verdict"] != "accepted":
            raise EconError(f"Current accepted {gate} review required")
    fingerprints = state["artifacts"]
    missing = set(roles) | {"attribution", "novelty"}
    if missing - fingerprints.keys():
        raise EconError("Missing selected artifacts, attribution or novelty record")
    attribution = json.loads(project.content(fingerprints["attribution"]["sha256"]))
    fields = {
        "title",
        "summary",
        "field",
        "date",
        "version",
        "authors",
        "source",
        "citations",
        "contributions",
        "corrections",
    }
    if (
        type(attribution) is not dict
        or set(attribution) != fields
        or not all(
            _line(attribution[key], 512)
            for key in ("title", "summary", "field", "date", "version", "contributions")
        )
        or not VERSION.fullmatch(attribution["version"])
        or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", attribution["date"])
        or not _public_url(attribution["source"])
        or not all(
            type(attribution[key]) is list and len(attribution[key]) <= 32
            for key in ("authors", "citations", "corrections")
        )
        or not attribution["authors"]
        or not attribution["citations"]
        or not all(_line(name, 150) for name in attribution["authors"])
        or not all(_public_url(link) for link in attribution["citations"])
        or not all(_line(note, 512) for note in attribution["corrections"])
        or (attribution["version"] != "v1" and not attribution["corrections"])
    ):
        raise EconError("Invalid release attribution, citation or correction fields")
    data = {
        FILES[role]: project.content(fingerprints[role]["sha256"]) for role in roles
    }

    # JSON scalar strings are also safe YAML quoted strings for CFF.
    def quoted(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    authors = "".join(f"  - name: {quoted(name)}\n" for name in attribution["authors"])
    data["CITATION.cff"] = (
        "cff-version: 1.2.0\nmessage: Cite this exact result version.\n"
        f"title: {quoted(attribution['title'])}\nversion: {attribution['version']}\nauthors:\n{authors}"
    ).encode()
    data["verification/README.md"] = (
        b"# Verification\n\n"
        b"Verify each file against result.json. Replay Model.lean, Challenge.lean and Solution.lean "
        b"using the digest-pinned verifier described in lean/environment.json. The target checks the "
        b"stated formal claim. The economic audit covers the relation to the source model.\n"
    )
    review_fields = ("statement", "replay", "economic", "mathematical", "didactic")
    data["verification/report.json"] = encode(
        {
            "schema": "synth.econ.public-review.v1",
            "checks": {
                gate: {
                    "verdict": "accepted",
                    "artifact_sha256": {
                        FILES[role]: sha
                        for role, sha in project.current(state, gate)["basis"][
                            "files"
                        ].items()
                        if role in roles
                    },
                }
                for gate in review_fields
            },
        }
    )
    result = {
        "schema": SCHEMA,
        "id": state["id"],
        **attribution,
        "formal_coverage": "approved target",
        "review": "verified",
        "contamination": "public on release",
        "artifacts": {name: digest(raw) for name, raw in sorted(data.items())},
    }
    return result, data


def approve(
    project: Project,
    roles: list[str],
    actor: str,
    note: str,
    *,
    expected: int,
    sha: str,
) -> None:
    state = project.read()
    result, _ = manifest(project, state, roles)
    if not SHA.fullmatch(sha) or sha != digest(encode(result)):
        raise EconError("Publication approval must bind the exact preview manifest")
    project.review(
        "publication",
        "accepted",
        actor,
        Role.HUMAN,
        note,
        expected=expected,
        release_digest=sha,
    )


def build(project: Project, roles: list[str], output: Path) -> dict:
    state = project.read()
    result, data = manifest(project, state, roles)
    sha = digest(encode(result))
    key, version = result["id"], result["version"]
    approval = project.current(state, "publication")
    approved = bool(
        approval
        and approval["verdict"] == "accepted"
        and approval["release_digest"] == sha
    )
    target = output.resolve()
    if target.exists() or target.is_relative_to(project.root):
        raise EconError(
            "Preview needs a new output directory outside the private project"
        )
    # A local review directory deliberately stays private, including its staging tree.
    with tempfile.TemporaryDirectory(
        dir=target.parent, prefix=".econ-archive-"
    ) as scratch:
        folder = Path(scratch) / "preview"
        folder.mkdir(mode=0o700)
        item = folder / "archive" / "results" / key / version
        item.mkdir(parents=True)
        for name, raw in data.items():
            path = item / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        (item / "result.json").write_bytes(encode(result))
        (item.parent / "result.json").write_bytes(encode(result))
        (folder / "archive" / "README.md").write_text(
            "# Synth Econ Results\n\n"
            "Versioned economic theory results, proof artifacts and reproducibility records.\n"
            "See CATALOG.md for results and HISTORY.md for corrections.\n",
            encoding="utf-8",
        )
        (folder / "archive" / "CATALOG.md").write_text(
            f"# Catalog\n\n- [{result['title']} ({version})](results/{key}/{version}/result.json)\n",
            encoding="utf-8",
        )
        (folder / "archive" / "HISTORY.md").write_text(
            f"# History\n\n## {key} {version}\n\n"
            + "\n".join(f"- {note}" for note in result["corrections"])
            + "\n",
            encoding="utf-8",
        )
        (folder / "archive" / "CONTRIBUTING.md").write_text(
            "# Corrections\n\nInclude the version, affected claim, location and evidence. "
            "Corrected versions preserve the earlier result and record the correction.\n",
            encoding="utf-8",
        )
        if "submission" in state["artifacts"]:
            package = folder / "private-submission"
            package.mkdir(mode=0o700)
            (package / "submission.md").write_bytes(
                project.content(state["artifacts"]["submission"]["sha256"])
            )
            (package / "manuscript.md").write_bytes(data["paper.md"])
            (package / "CITATION.cff").write_bytes(data["CITATION.cff"])
            (package / "result.json").write_bytes(encode(result))
            (package / "README.md").write_text(
                f"# Private submission dossier\n\nSee ../archive/results/{key}/{version}/ "
                "for the pinned verification and reproducibility files.\n",
                encoding="utf-8",
            )
        summary = {field: result[field] for field in PUBLIC_FIELDS - {"url"}}
        summary["url"] = f"{PUBLIC_REPOSITORY}/tree/main/solutions/{key}/{version}"
        catalog = {"schema": CATALOG, "results": [summary] if approved else []}
        (folder / "catalog.json").write_bytes(encode(catalog))
        (folder / "preview.json").write_bytes(
            encode({"manifest_sha256": sha, "human_approved": approved})
        )
        if output.exists():
            raise EconError("Another preview claimed the output location")
        shutil.move(folder, target)
    return {"manifest_sha256": sha, "human_approved": approved}


def verify_archive(folder: Path) -> dict:
    """Verify the exact bytes in one public result version."""
    folder = folder.resolve(strict=True)

    def read(path: str, limit: int) -> bytes:
        file = folder / path
        if file.resolve() != file or not file.is_file():
            raise EconError(f"Expected an ordinary archive file: {path}")
        with file.open("rb") as stream:
            data = stream.read(limit + 1)
        if not 0 < len(data) <= limit:
            raise EconError(f"Invalid archive size: {path}")
        return data

    raw = read("result.json", 256 * 1024)
    result = json.loads(raw)
    extra = {"CITATION.cff", "verification/README.md", "verification/report.json"}
    fields = (
        result.get("artifacts")
        if type(result) is dict and result.get("schema") == SCHEMA
        else None
    )
    if (
        type(fields) is not dict
        or not ({FILES[role] for role in REQUIRED} | extra)
        <= fields.keys()
        <= set(FILES.values()) | extra
    ):
        raise EconError("Invalid result manifest or unexpected public files")
    expected_files = set(fields) | {"result.json"}
    expected_dirs = {str(Path(name).parent) for name in fields}
    for directory in [".", *sorted(expected_dirs - {"."})]:
        base = folder / directory
        if base.is_symlink() or not base.is_dir():
            raise EconError("Unsafe archive directory")
        for entry in base.iterdir():
            rel = str(entry.relative_to(folder))
            if entry.is_symlink() or rel not in (
                expected_dirs if entry.is_dir() else expected_files
            ):
                raise EconError("Unexpected archive entry")
    for name, sha in fields.items():
        if (
            type(sha) is not str
            or not SHA.fullmatch(sha)
            or digest(read(name, 16 * 1024 * 1024)) != sha
        ):
            raise EconError(f"Artifact digest mismatch: {name}")
    return {"manifest_sha256": digest(raw), "artifacts_verified": len(fields)}


def import_result(folder: Path, root: Path, expected_sha256: str) -> Project:
    """Open a pinned result as a private reading copy. Import no approval authority."""
    if not SHA.fullmatch(expected_sha256):
        raise EconError("Expected a pinned archive manifest digest")
    checked = verify_archive(folder)
    if checked["manifest_sha256"] != expected_sha256:
        raise EconError("Archive manifest differs from the selected version")
    raw = (folder / "result.json").read_bytes()
    if digest(raw) != expected_sha256:
        raise EconError("Archive changed during import")
    result = json.loads(raw)
    if not _line(result.get("title"), 512):
        raise EconError("Invalid result title")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = root / ("result-" + expected_sha256)
    if destination.exists():
        raise EconError("Reading copy already imported. Resume from private projects.")
    with tempfile.TemporaryDirectory(dir=root) as scratch:
        project = Project.create(
            Path(scratch) / "reading",
            "study-" + expected_sha256[:32],
            result["title"],
            "archive",
        )
        for role, name in FILES.items():
            if name in result["artifacts"]:
                sha = project.put(
                    role, folder / name, "archive", expected=project.read()["revision"]
                )
                if sha != result["artifacts"][name]:
                    raise EconError("Archive changed during import")
        private = project.root / "origin.json"
        private.write_bytes(encode({"sha256": expected_sha256, "result": result}))
        project.root.rename(destination)
    return Project(destination)
