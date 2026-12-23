"""Turn one recorded Harbor trial folder into a trace run and its objects."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .synth_econ_trace import (
    _VALID_PART_ORIGINS,
    _VALID_PART_ROLES,
    AtifFormatError,
    CallStatus,
    Coverage,
    EconTraceStore,
    GapKind,
    GapRecord,
    PartOrigin,
    PartRole,
    RedactionRecord,
    TimedAttempt,
    TraceCall,
    TraceCoverageError,
    TraceParent,
    TracePart,
    TraceRun,
    TraceValidationError,
    _encode_json,
    _extract_tool_outputs,
    _is_nonempty_str,
    _is_sha256,
    _normalize_call_status,
    _read_events,
    _read_regular_bytes_nofollow,
    _reject_symlink,
    event_gap_object,
    import_atif_trajectory,
    validate_atif_trajectory,
)
from .synth_econ_trace_codex import (
    CodexRecordError,
    CodexRequest,
    PassEnd,
    PassEnding,
    read_pass_end,
    stream_usage,
    tool_facts,
    usage_rows,
)
from .synth_econ_trace_events import EventStream
from .synth_econ_trace_lineage import RunKind
from .synth_econ_trace_trial import (
    PASS_PREFIX,
    TRIAL_FILES_SCHEMA,
    TrialRefusal,
    TrialRefusedError,
    TrialSpan,
    scan_trial,
)

__all__ = ["NO_RECORDED_END_SCHEMA", "import_harbor_trial"]

# Stands in for the failure of a call that stopped with neither completed.json nor failure.json.
NO_RECORDED_END_SCHEMA = "econ-trace.no-recorded-end/1"


def _read_json_if_exists(path: Path) -> Any | None:
    if not path.exists():
        return None
    raw = _read_regular_bytes_nofollow(path, label=str(path))
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _extract_pass_sort_key(
    pass_dir: Path,
    *,
    atif_call_meta: Mapping[str, Mapping[str, Any]],
) -> tuple[int, int, str, str, bool]:
    """Return deterministic sort key prioritizing explicit dispatch_seq over timestamps.

    Returns ``(priority_tier, dispatch_seq_or_0, timestamp_str, dir_name, used_timestamp_fallback)``.
    """
    req = _read_json_if_exists(pass_dir / "request.json")
    meta = atif_call_meta.get(pass_dir.name, {})
    req_dict = req if isinstance(req, Mapping) else {}
    call_id = str(req_dict.get("call_id") or meta.get("call_id") or pass_dir.name)
    meta = atif_call_meta.get(call_id, meta)

    dispatch_seq = req_dict.get("dispatch_seq")
    if type(dispatch_seq) is not int:
        dispatch_seq = meta.get("dispatch_seq")
    if type(dispatch_seq) is int:
        return (0, dispatch_seq, "", pass_dir.name, False)

    if CodexRequest.matches(req):
        started_at = _codex_request(pass_dir).started_at
    else:
        started_at = req_dict.get("started_at") or meta.get("started_at") or meta.get("timestamp")
    if isinstance(started_at, str) and started_at:
        return (1, 0, started_at, pass_dir.name, True)

    return (2, 0, "", pass_dir.name, True)


def _codex_request(pass_dir: Path) -> CodexRequest:
    raw = _read_regular_bytes_nofollow(pass_dir / "request.json", label="request.json")
    try:
        return CodexRequest.from_bytes(raw)
    except CodexRecordError as exc:
        raise TraceValidationError(exc.code.value, f"{pass_dir.name}: {exc.detail}") from exc


def _codex_end(pass_dir: Path) -> PassEnd:
    raws = [
        _read_regular_bytes_nofollow(path, label=path.name) if path.exists() else None
        for path in (pass_dir / "completed.json", pass_dir / "failure.json")
    ]
    try:
        return read_pass_end(*raws)
    except CodexRecordError as exc:
        raise TraceValidationError(exc.code.value, f"{pass_dir.name}: {exc.detail}") from exc


_CALL_STATUS_OF_PASS = {
    PassEnding.COMPLETED: CallStatus.COMPLETED,
    PassEnding.FAILED: CallStatus.FAILED,
    PassEnding.INTERRUPTED: CallStatus.INTERRUPTED,
    PassEnding.NOT_RECORDED: CallStatus.INTERRUPTED,
}


def _calls_from_usage_rows(raw: bytes, *, run_id: str) -> list[TraceCall]:
    """Calls whose prompt, events and answer are gone. Only model, status and usage are known."""
    try:
        rows = usage_rows(raw)
    except CodexRecordError as exc:
        raise TraceValidationError(exc.code.value, exc.detail) from exc
    return [
        TraceCall(
            id=f"{run_id}-usage-row-{number:03d}",
            model=row.model,
            status=(CallStatus.COMPLETED if row.turns else CallStatus.INTERRUPTED).value,
            usage=row.usage.known() if row.usage is not None else None,
            dispatch_seq=number,
        )
        for number, row in enumerate(rows, 1)
    ]


def _usage_journal_difference(raw: bytes, calls: Sequence[TraceCall]) -> str | None:
    """Compare the controller's own usage journal with the calls. ``None`` means they agree."""
    try:
        rows = usage_rows(raw)
    except CodexRecordError as exc:
        raise TraceValidationError(exc.code.value, exc.detail) from exc
    journal = sorted(_encode_json(row.usage.known()) for row in rows if row.usage is not None)
    traced = sorted(_encode_json(call.usage) for call in calls if call.usage is not None)
    if journal == traced:
        return None
    return (
        f"The controller's usage journal has {len(journal)} calls with usage "
        f"and the event logs have {len(traced)}"
    )


def import_harbor_trial(
    trial_dir: Path,
    store: EconTraceStore,
    *,
    run_id: str,
    stage: str = "discovery",
    kind: str = RunKind.ROOT.value,
    parents: Sequence[TraceParent] = (),
    runner: str = "harbor",
    default_model: str = "unknown",
    missing_gaps: Sequence[str | GapRecord] = (),
    redactions: Sequence[RedactionRecord] = (),
    extra_evidence: Sequence[str] = (),
    require_complete: bool = False,
    append: bool = True,
    select_last_output: bool = True,
) -> TraceRun:
    """Import a Harbor trial directory into an ``econ-trace/1`` run and content-addressed objects.

    Maps:
    - ``task.toml``, ``instruction.md``, ``result.json``, ``exception.*``, ``verifier/*``,
      ``inputs/*``, ``progress/*``, ``experiments/*``, ``drafts/*``, ``checkpoints/*`` -> ``evidence``
      (and checkpoints/outputs -> ``outputs``)
    - ``agent/trajectory.json`` (ATIF v2/v1.x) -> ``evidence`` + call metadata (or calls when
      no ``agent/codex-pass-*`` directories exist)
    - ``agent/codex-pass-*`` -> ordered ``calls`` (``request.json`` -> ``config``, ``prompt.md`` ->
      ``request``, ``events.jsonl.gz``/``events.jsonl`` -> ``events``, ``answer.json`` -> ``answer``,
      ``failure.json`` -> ``failure`` with failure taking precedence over any leftover answer!)
    """
    tdir = Path(trial_dir)
    _reject_symlink(tdir, label="Harbor trial directory")
    if not tdir.is_dir():
        raise TraceValidationError("missing_trial_dir", f"Harbor trial directory not found: {tdir}")

    evidence: list[str] = list(extra_evidence)
    outputs: list[str] = []
    detected_gaps: list[GapRecord] = []

    def add_gap(description: str) -> None:
        detected_gaps.append(
            GapRecord(
                kind=GapKind.MISSING.value,
                description=description,
                affected_stage=stage,
                run_id=run_id,
            )
        )

    try:
        trial = scan_trial(tdir)
    except TrialRefusedError as exc:
        raise TraceValidationError(exc.code.value, f"{tdir.name}: {exc.detail}") from exc

    def add_evidence_file(path: Path) -> str | None:
        if path.exists() and path.is_file():
            sha = store.put_file(path)
            if sha not in evidence:
                evidence.append(sha)
            return sha
        return None

    def add_output_file(path: Path) -> str | None:
        if path.exists() and path.is_file():
            sha = store.put_file(path)
            if sha not in outputs:
                outputs.append(sha)
            return sha
        return None

    # Core Harbor trial files
    add_evidence_file(tdir / "task.toml")
    add_evidence_file(tdir / "instruction.md")
    result_sha = add_evidence_file(tdir / "result.json")
    result_data = _read_json_if_exists(tdir / "result.json")

    # Trial exceptions (kept distinct from solver call outcomes!)
    for exc_name in ("exception.txt", "exception.json", "trial_exception.json"):
        add_evidence_file(tdir / exc_name)

    # Supporting artifacts directories
    for ev_dir_name in ("inputs", "progress", "experiments", "drafts"):
        sub = tdir / ev_dir_name
        if sub.is_dir():
            for child in sorted(p for p in sub.rglob("*") if p.is_file()):
                add_evidence_file(child)

    # Checkpoints are both run evidence and outputs (so resume runs can pin them!)
    checkpoints_dir = tdir / "checkpoints"
    if checkpoints_dir.is_dir():
        for child in sorted(p for p in checkpoints_dir.rglob("*") if p.is_file()):
            sha = add_evidence_file(child)
            if sha is not None and sha not in outputs:
                outputs.append(sha)

    # Verifier receipts: missing verifier output is distinct from an unsuccessful solver call
    verifier_dir = tdir / "verifier"
    verifier_files = (
        sorted(p for p in verifier_dir.rglob("*") if p.is_file()) if verifier_dir.is_dir() else []
    )
    if verifier_files:
        for vf in verifier_files:
            add_evidence_file(vf)
    else:
        detected_gaps.append(
            GapRecord(
                kind=GapKind.MISSING.value,
                description="Missing verifier output (distinct from solver call outcome)",
                affected_stage=stage,
                run_id=run_id,
            )
        )

    # Explicit outputs directory
    outputs_dir = tdir / "outputs"
    if outputs_dir.is_dir():
        for child in sorted(p for p in outputs_dir.rglob("*") if p.is_file()):
            add_output_file(child)

    # ATIF trajectory (agent/trajectory.json or trajectory.json)
    atif_path = tdir / "agent" / "trajectory.json"
    if not atif_path.is_file():
        alt_atif = tdir / "trajectory.json"
        atif_path = alt_atif if alt_atif.is_file() else atif_path

    atif_payload: dict[str, Any] | None = None
    atif_call_meta: dict[str, dict[str, Any]] = {}
    if atif_path.is_file():
        raw_atif = _read_regular_bytes_nofollow(atif_path, label="agent/trajectory.json")
        try:
            loaded = json.loads(raw_atif.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AtifFormatError("atif_invalid_json", f"cannot parse {atif_path}: {exc}") from exc
        validate_atif_trajectory(loaded)
        atif_payload = loaded
        atif_sha = store.put_bytes(raw_atif)
        if atif_sha not in evidence:
            evidence.append(atif_sha)
        for step in loaded.get("steps", ()):
            if not isinstance(step, Mapping):
                continue
            extra = step.get("extra") if isinstance(step.get("extra"), Mapping) else {}
            cid = step.get("call_id") or extra.get("call_id")
            if _is_nonempty_str(cid):
                atif_call_meta[str(cid)] = dict(step)

    # Discover agent/codex-pass-* directories
    agent_dir = tdir / "agent"
    pass_dirs = (
        [
            p
            for p in agent_dir.iterdir()
            if p.is_dir() and not p.is_symlink() and p.name.startswith(PASS_PREFIX)
        ]
        if agent_dir.is_dir()
        else []
    )

    calls: list[TraceCall] = []
    if pass_dirs:
        keyed = [
            (_extract_pass_sort_key(pdir, atif_call_meta=atif_call_meta), pdir)
            for pdir in pass_dirs
        ]
        keyed.sort(key=lambda pair: pair[0][:4])

        # Disclose timestamp/missing-dispatch ambiguity if fallback ordering was used with ties/missing keys
        fallback_items = [k for k, _ in keyed if k[4]]
        if len(pass_dirs) > 1 and fallback_items:
            timestamps = [k[2] for k in fallback_items]
            if any(k[0] == 2 for k in fallback_items) or len(set(timestamps)) < len(timestamps):
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description="Call dispatch order inferred without unique explicit dispatch_seq",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

        atif_agent_model = (
            str(atif_payload.get("agent", {}).get("model"))
            if isinstance(atif_payload, Mapping)
            and isinstance(atif_payload.get("agent"), Mapping)
            and _is_nonempty_str(atif_payload["agent"].get("model"))
            else default_model
        )

        for seq_idx, (sort_key, pdir) in enumerate(keyed, 1):
            req_path = pdir / "request.json"
            prompt_path = pdir / "prompt.md"
            events_gz_path = pdir / "events.jsonl.gz"
            events_plain_path = pdir / "events.jsonl"
            answer_path = pdir / "answer.json"
            failure_path = pdir / "failure.json"

            req_data = _read_json_if_exists(req_path)
            req_dict = req_data if isinstance(req_data, Mapping) else {}
            call_id = str(req_dict.get("call_id") or pdir.name)
            atif_step = atif_call_meta.get(call_id, atif_call_meta.get(pdir.name, {}))

            model = str(
                req_dict.get("model")
                or atif_step.get("model")
                or atif_agent_model
            )

            config_sha = store.put_file(req_path) if req_path.is_file() else None
            if config_sha is None:
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing request.json for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            request_sha = store.put_file(prompt_path) if prompt_path.is_file() else None
            if request_sha is None:
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing prompt.md for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            recorded = _codex_request(pdir) if CodexRequest.matches(req_data) else None
            end = _codex_end(pdir) if recorded is not None else None

            events_path = events_gz_path if events_gz_path.is_file() else events_plain_path
            events_sha: str | None = None
            stream: EventStream | None = None
            if events_path.is_file():
                events_sha = store.put_file(events_path)
                stream = _read_events(
                    store.objects.get_bytes(events_sha), call_id=call_id, digest=events_sha
                )
                if not stream.complete:
                    evidence.append(
                        store.put_bytes(event_gap_object(stream, call_id=call_id, digest=events_sha))
                    )
                    add_gap(stream.describe_gaps(call_id))
            else:
                add_gap(f"Missing events stream for call {call_id}")

            # Build ordered parts from explicit request.json parts (or prompt.md)
            parts: list[TracePart] = []
            raw_parts = req_dict.get("parts")
            if isinstance(raw_parts, list) and raw_parts:
                for rp in raw_parts:
                    if not isinstance(rp, Mapping):
                        continue
                    role = str(rp.get("role", PartRole.USER.value))
                    origin = str(rp.get("origin", PartOrigin.RUNNER.value))
                    text_val = rp.get("text")
                    text_sha: str | None = None
                    if isinstance(text_val, str):
                        text_sha = (
                            text_val
                            if _is_sha256(text_val) and store.objects.has(text_val)
                            else store.put_text(text_val)
                        )
                    atts: list[str] = []
                    for att in rp.get("attachments", ()):
                        if isinstance(att, str):
                            if _is_sha256(att) and store.objects.has(att):
                                atts.append(att)
                            elif (pdir / att).is_file():
                                atts.append(store.put_file(pdir / att))
                            elif (tdir / att).is_file():
                                atts.append(store.put_file(tdir / att))
                            else:
                                atts.append(store.put_text(att))
                    if text_sha is not None or atts:
                        parts.append(
                            TracePart(
                                role=role if role in _VALID_PART_ROLES else PartRole.USER.value,
                                origin=origin if origin in _VALID_PART_ORIGINS else PartOrigin.RUNNER.value,
                                text=text_sha,
                                attachments=tuple(atts),
                            )
                        )
            elif request_sha is not None:
                parts.append(
                    TracePart(
                        role=PartRole.USER.value,
                        origin=PartOrigin.RUNNER.value,
                        text=request_sha,
                    )
                )

            # Preserve BOTH answer.json and failure.json; failure ALWAYS takes precedence!
            has_answer = answer_path.is_file() and answer_path.stat().st_size > 0
            answer_sha = store.put_file(answer_path) if has_answer else None
            failure_sha = store.put_file(failure_path) if failure_path.is_file() else None
            failure_data = _read_json_if_exists(failure_path)
            if end is not None:
                status = _CALL_STATUS_OF_PASS[end.ending].value
                if end.ending is PassEnding.NOT_RECORDED:
                    add_gap(f"No recorded end for call {call_id}")
                    failure_sha = store.put_json({"schema": NO_RECORDED_END_SCHEMA, "call": call_id})
                elif end.ending is PassEnding.COMPLETED and answer_sha is None:
                    add_gap(f"Missing answer for completed call {call_id}")
            elif failure_sha is not None:
                raw_fail_status = (
                    failure_data.get("status") if isinstance(failure_data, Mapping) else None
                )
                status = _normalize_call_status(raw_fail_status, has_failure=True)
            elif answer_sha is not None:
                status = CallStatus.COMPLETED.value
            else:
                status = CallStatus.INTERRUPTED.value
                detected_gaps.append(
                    GapRecord(
                        kind=GapKind.MISSING.value,
                        description=f"Missing both answer.json and failure.json for call {call_id}",
                        affected_stage=stage,
                        run_id=run_id,
                    )
                )

            usage = (
                dict(atif_step["usage"])
                if isinstance(atif_step.get("usage"), Mapping)
                else (
                    dict(req_dict["usage"]) if isinstance(req_dict.get("usage"), Mapping) else None
                )
            )
            if usage is None and recorded is not None and stream is not None:
                reported = stream_usage(stream)
                usage = reported.known() if reported is not None else None
                if usage is None:
                    add_gap(f"Token usage is unknown for call {call_id}")
            budget = (
                dict(req_dict["budget"])
                if isinstance(req_dict.get("budget"), Mapping)
                else (
                    dict(atif_step["budget"])
                    if isinstance(atif_step.get("budget"), Mapping)
                    else None
                )
            )
            branch_id = str(
                req_dict.get("branch_id") or atif_step.get("branch_id") or "main"
            )
            dispatch_seq = sort_key[1] if sort_key[0] == 0 else seq_idx
            tool_calls = tuple(
                dict(tc) for tc in atif_step.get("tool_calls", ()) if isinstance(tc, Mapping)
            )
            tool_outputs = tuple(_extract_tool_outputs(atif_step))
            started_at = req_dict.get("started_at") or atif_step.get("timestamp")
            ended_at = req_dict.get("ended_at") or atif_step.get("ended_at")
            duration_ms = (
                float(atif_step["duration_ms"])
                if isinstance(atif_step.get("duration_ms"), (int, float))
                else None
            )
            if recorded is not None and end is not None:
                started_at, ended_at = recorded.started_at, end.ended_at
                duration_ms = end.duration_ms(started_at)
                facts = tool_facts(stream) if stream is not None else ()
                tool_calls = tuple(fact.call() for fact in facts)
                results = [fact.result() for fact in facts]
                tool_outputs = tuple(result for result in results if result is not None)
                for fact in facts:
                    if not fact.settled:
                        add_gap(f"No result for tool call {fact.id} of call {call_id}")

            call = TraceCall(
                id=call_id,
                model=model,
                parts=tuple(parts),
                request=request_sha,
                config=config_sha,
                events=events_sha,
                answer=answer_sha,
                failure=failure_sha,
                status=status,
                usage=usage,
                outcome={
                    "status": status,
                    "failure_precedence": bool(answer_sha is not None and failure_sha is not None),
                },
                branch_id=branch_id,
                dispatch_seq=dispatch_seq,
                started_at=started_at,
                ended_at=ended_at,
                duration_ms=duration_ms,
                budget=budget,
                tool_calls=tool_calls,
                tool_outputs=tool_outputs,
            )
            calls.append(call)
            if status == CallStatus.COMPLETED.value and answer_sha is not None and answer_sha not in outputs:
                outputs.append(answer_sha)
    elif atif_payload is not None:
        # Fallback to ATIF trajectory calls when no codex-pass-* directories exist
        atif_run = import_atif_trajectory(
            atif_payload,
            store,
            run_id=run_id,
            stage=stage,
            kind=kind,
            parents=parents,
            runner=runner,
            default_model=default_model,
            append=False,
        )
        calls.extend(atif_run.calls)
        for ev in atif_run.evidence:
            if ev not in evidence:
                evidence.append(ev)
        for out in atif_run.outputs:
            if out not in outputs:
                outputs.append(out)
    elif (agent_dir / "codex-usage.jsonl").is_file():
        raw_rows = _read_regular_bytes_nofollow(
            agent_dir / "codex-usage.jsonl", label="codex-usage.jsonl"
        )
        calls.extend(_calls_from_usage_rows(raw_rows, run_id=run_id))
        if calls:
            add_gap(
                f"Only a usage row is left of each of {len(calls)} calls: "
                "prompts, event logs, answers and times are missing"
            )

    if not calls and store.coverage != Coverage.HUMAN_ONLY.value:
        other_log = (agent_dir / "claude-events.jsonl").is_file()
        refusal = (
            TrialRefusal.RUNNER_LOG_NOT_SUPPORTED if other_log else TrialRefusal.NO_RECORDED_CALL
        )
        raise TraceCoverageError(refusal.value, f"Harbor trial {tdir.name!r} records no call to import")

    usage_path = agent_dir / "codex-usage.jsonl"
    if pass_dirs and usage_path.is_file():
        difference = _usage_journal_difference(
            _read_regular_bytes_nofollow(usage_path, label="codex-usage.jsonl"), calls
        )
        if difference is not None:
            add_gap(difference)

    # Every other file of the trial, with its name, so nothing kept is left out unnoticed.
    index: list[dict[str, Any]] = []
    for item in trial.files:
        sha = add_evidence_file(item.path)
        if sha is not None:
            index.append({"path": item.name, "sha256": sha, "bytes": item.path.stat().st_size})
    evidence.append(store.put_json({"schema": TRIAL_FILES_SCHEMA, "files": index}))
    for name, reason in trial.skipped:
        add_gap(f"Trial file {name} was not read: it is {reason.value}")
    for item in trial.drafts:
        add_output_file(item.path)
    inherited = agent_dir / "parent.md"
    if str(kind) == RunKind.ROOT.value and inherited.is_file() and inherited.stat().st_size:
        add_gap("The trial began from an inherited draft, agent/parent.md, whose run is not named")

    # Ensure outputs has at least one artifact if any call produced a failure/answer or result.json
    if not outputs:
        for call in reversed(calls):
            candidate = call.failure or call.answer
            if candidate is not None:
                outputs.append(candidate)
                break
    if not outputs and result_sha is not None:
        outputs.append(result_sha)

    # Apply explicit missing gaps and redactions
    for g in missing_gaps:
        if isinstance(g, GapRecord):
            detected_gaps.append(g)
        elif _is_nonempty_str(g):
            detected_gaps.append(
                GapRecord(
                    kind=GapKind.MISSING.value,
                    description=g,
                    affected_stage=stage,
                    run_id=run_id,
                )
            )

    for red in redactions:
        red_sha = store.record_redaction(red, persist=False)
        if red_sha not in evidence:
            evidence.append(red_sha)

    for gap in detected_gaps:
        store.record_gap(gap, persist=False)

    # Extract timed attempt from result.json if timing/spend is recorded
    timed_attempt: TimedAttempt | None = None
    if isinstance(result_data, Mapping):
        span = TrialSpan.from_result(result_data)
        wall = result_data.get("wall_seconds", result_data.get("duration_seconds"))
        if wall is None and span is not None:
            wall = span.wall_seconds
        cost = result_data.get("cost_usd")
        usage = result_data.get("usage") if isinstance(result_data.get("usage"), Mapping) else {}
        if wall is not None or cost is not None or usage:
            timed_attempt = TimedAttempt(
                attempt_id=str(result_data.get("attempt_id") or f"{run_id}-timed"),
                run_id=run_id,
                stage=stage,
                status=(
                    calls[-1].status
                    if calls
                    else str(result_data.get("status", CallStatus.COMPLETED.value))
                ),
                wall_seconds=float(wall) if isinstance(wall, (int, float)) else None,
                cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
                usage=dict(usage),
                result_artifact=(outputs[-1] if outputs else None),
                started_at=span.started_at if span is not None else result_data.get("started_at"),
                ended_at=span.ended_at if span is not None else result_data.get("ended_at"),
            )

    if require_complete:
        if store.gaps or store.gap_records or store.redactions:
            raise TraceCoverageError(
                "complete_with_gaps",
                f"Harbor trial {tdir.name!r} has {len(store.gaps)} gap(s) and cannot be marked complete",
            )
        if not evidence:
            raise TraceCoverageError(
                "complete_missing_evidence",
                f"Harbor trial {tdir.name!r} has no evidence and cannot be marked complete",
            )
        for call in calls:
            if not call.parts or call.request is None or call.config is None or call.events is None:
                raise TraceCoverageError(
                    "complete_missing_call_fields",
                    f"call {call.id!r} missing required fields for coverage='complete'",
                )

    run = TraceRun(
        id=run_id,
        runner=runner,
        stage=stage,
        kind=str(kind),
        parents=tuple(parents),
        calls=tuple(calls),
        evidence=tuple(evidence),
        outputs=tuple(outputs),
    )

    if append:
        if require_complete:
            store.coverage = Coverage.COMPLETE.value
        elif store.gaps and store.coverage == Coverage.COMPLETE.value:
            store.coverage = Coverage.PARTIAL.value
        store.append_run(
            run,
            select_artifact=(outputs[-1] if select_last_output and outputs else None),
            timed_attempt=timed_attempt,
        )
    return run
