"""Every failure an ACP request can meet, as the one error its host receives (SUB-603)."""

from __future__ import annotations

import errno
import re
from collections.abc import Mapping
from enum import StrEnum

from ..client import Rejected
from ..installer import InstallRefused
from ..native import NativeRuntimeRefused
from ..profile_cli import ProfileCliRefused
from ..runtime_refusal import RuntimeUnreachable
from ..runtimes import RuntimeControlRefused
from ..session import DaemonStartupFailed
from ..session_client import SessionClientError
from .protocol import AcpErrorCode, AcpProtocolError

__all__ = ["Service", "as_protocol_error"]

# The runtime sends some refusals as a bare code in place of a sentence.
_BARE_CODE = re.compile(r"[a-z][a-z0-9_]*")


class Service(StrEnum):
    """Which part of Synth Code failed."""

    ENGINE = "engine"
    ENGINE_SOCKET = "engine_socket"
    SESSION_CLIENT = "session_client"
    PROFILE = "profile"
    INSTALLER = "installer"
    NATIVE_RUNTIME = "native_runtime"
    RUNTIME_CONTROL = "runtime_control"
    FILE_SYSTEM = "file_system"
    ACP_ADAPTER = "acp_adapter"


def as_protocol_error(error: Exception, *, stage: str) -> AcpProtocolError:
    """ERROR with its own code, service, stage and cause. STAGE is the ACP method being served."""
    match error:
        case AcpProtocolError():
            return error
        case Rejected():
            return _engine_refusal(error, stage)
        case SessionClientError():
            code = AcpErrorCode.DELIVERY_IN_DOUBT if error.in_doubt else AcpErrorCode.INVALID_REQUEST
            return _refused(code, error.code, Service.SESSION_CLIENT, error.stage, error.detail, error.ids)
        case ProfileCliRefused():
            return _refused(
                AcpErrorCode.INVALID_REQUEST, error.code, Service.PROFILE, error.stage, error.detail, error.ids
            )
        case InstallRefused():
            return _refused(
                AcpErrorCode.INTERNAL_ERROR, error.code, Service.INSTALLER, error.stage, str(error)
            )
        case NativeRuntimeRefused():
            ids = {"path": str(error.path), "expected": error.expected, "actual": error.actual}
            return _refused(
                AcpErrorCode.INTERNAL_ERROR, error.code, Service.NATIVE_RUNTIME, "verify", str(error), ids
            )
        case RuntimeControlRefused():
            return _refused(
                AcpErrorCode.INTERNAL_ERROR,
                error.code,
                Service.RUNTIME_CONTROL,
                error.stage,
                error.detail,
                error.ids,
            )
        case DaemonStartupFailed():
            ids = {"exitStatus": error.exit_status, "log": str(error.log)}
            return _refused(
                AcpErrorCode.INTERNAL_ERROR, "engine_start_failed", Service.ENGINE, "start", str(error), ids
            )
        case RuntimeUnreachable():
            refusal = error.payload()
            return _refused(
                AcpErrorCode.INTERNAL_ERROR,
                refusal["code"],
                Service.ENGINE_SOCKET,
                refusal["stage"],
                refusal["detail"],
                {"socket": refusal["socket"], "errno": refusal["errno"]},
            )
        case TimeoutError():
            return _refused(
                AcpErrorCode.DELIVERY_IN_DOUBT, "engine_reply_timeout", Service.ENGINE_SOCKET, stage, str(error)
            )
        case ConnectionError():
            return _refused(
                AcpErrorCode.DELIVERY_IN_DOUBT, "engine_connection_lost", Service.ENGINE_SOCKET, stage, str(error)
            )
        case OSError(errno=int(number)):
            name = errno.errorcode.get(number, str(number)).lower()
            return _refused(
                AcpErrorCode.INTERNAL_ERROR, f"file_system_{name}", Service.FILE_SYSTEM, stage, str(error)
            )
        case _:
            detail = f"{type(error).__name__}: {error}"
            return _refused(
                AcpErrorCode.INTERNAL_ERROR, "internal_error", Service.ACP_ADAPTER, stage, detail
            )


def _engine_refusal(error: Rejected, stage: str) -> AcpProtocolError:
    """The runtime's refusal in its own words; a refusal it gave no code is ``engine_refused``."""
    text = str(error)
    given = next((part for part in (error.refusal, error.fault) if isinstance(part, Mapping)), {})
    code = given.get("code") or (text if _BARE_CODE.fullmatch(text) else "engine_refused")
    detail = given.get("detail") or given.get("label") or text
    ids = {key: value for key, value in given.items() if key not in {"code", "stage", "detail", "label"}}
    return _refused(
        AcpErrorCode.INVALID_REQUEST, str(code), Service.ENGINE, str(given.get("stage") or stage), str(detail), ids
    )


def _refused(
    code: AcpErrorCode,
    error_code: str,
    service: Service,
    stage: str,
    cause: str,
    ids: Mapping[str, object] | None = None,
) -> AcpProtocolError:
    data = {**(ids or {}), "service": service.value, "stage": stage, "cause": cause}
    return AcpProtocolError(code, error_code, cause or error_code, data=data)
