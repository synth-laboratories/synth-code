#!/usr/bin/env python3
"""Keep the verified emSign incident fixes in runtime and release tooling.

Exported from beta ``public/scripts/check_security.py``; do not edit in the public repo.
The Rust trust-root floor applies only when the lock carries a TLS stack (``rustls``,
``reqwest`` or ``webpki-roots``): a runtime without one has no trust roots to pin, and
the result says so as ``rust_trust_roots.status = "no_tls_stack"``.
"""
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TLS_CRATES = frozenset({"rustls", "reqwest", "webpki-roots"})
WEBPKI_FLOOR = (1, 0, 11)


class SecurityFloorFailed(ValueError):
    """A security floor is not met; ``code`` names the floor."""

    def __init__(self, code: str, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code}: {detail}")


def version(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def require(condition: bool, code: str, detail: str) -> None:
    if not condition:
        raise SecurityFloorFailed(code, detail)


def rust_trust_roots(lock: dict) -> dict:
    packages = lock.get("package", [])
    tls = sorted({p["name"] for p in packages if p["name"] in TLS_CRATES})
    if not tls:
        return {"status": "no_tls_stack", "tls_crates": [], "webpki_roots": []}
    roots = [p["version"] for p in packages if p["name"] == "webpki-roots"]
    require(bool(roots), "rust_trust_root_missing", f"TLS crates {tls} without webpki-roots")
    require(all(version(v) >= WEBPKI_FLOOR for v in roots), "rust_trust_root_floor",
            f"webpki-roots {roots} below {'.'.join(map(str, WEBPKI_FLOOR))}")
    return {"status": "pinned", "tls_crates": tls, "webpki_roots": roots}


def check() -> dict:
    pins = json.loads((ROOT / "tools/pins.json").read_text())
    require(version(pins["uv"]["version"]) >= (0, 13, 4), "uv_floor", pins["uv"]["version"])
    result: dict = {
        "uv": pins["uv"]["version"],
        "rust_trust_roots": rust_trust_roots(tomllib.loads((ROOT / "Cargo.lock").read_text())),
    }
    for directory in [ROOT / "python", ROOT / "tools/publish"]:
        name = directory.relative_to(ROOT).as_posix()
        project = tomllib.loads((directory / "pyproject.toml").read_text())
        floors = [re.fullmatch(r"certifi>=(\d+\.\d+\.\d+)", dependency)
                  for dependency in project["project"]["dependencies"]]
        require(any(match and version(match[1]) >= (2026, 10, 19) for match in floors),
                "certifi_declared_floor", name)
        locked = tomllib.loads((directory / "uv.lock").read_text())
        certifi = next(p["version"] for p in locked["package"] if p["name"] == "certifi")
        require(version(certifi) >= (2026, 10, 19), "certifi_locked_floor", f"{name}: {certifi}")
        result[name] = {"certifi": certifi}
        if directory.name == "publish":
            sigstore = next(p["version"] for p in locked["package"] if p["name"] == "sigstore")
            require(version(sigstore) >= (4, 5, 1), "signer_floor", sigstore)
            result[name]["sigstore"] = sigstore
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(check(), sort_keys=True))
    except SecurityFloorFailed as error:
        print(json.dumps({"refused": {"code": error.code, "detail": error.detail}}, sort_keys=True))
        raise SystemExit(1)
