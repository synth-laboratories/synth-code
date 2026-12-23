from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import controller
import journal
import rollout
import trial_spec
from core import check, digest, encode, identifier

OPS = {
    **journal.OPERATIONS,
    "replay": "Verify the native trial journal without dispatching inference",
    "stream": "Read a page of trial transitions, measurements and latency points",
    "preflight": "Say what a submission would do, without storing it or calling a model",
    "submit": "Submit a pinned exact-match trial",
    "list": "List experiments. `answers_from` is `stand_in` when no real model answered",
    "status": "Read a trial. `answers_from` is `stand_in` when no real model answered",
    "trace": "Read redacted rollout steps",
    "cancel": "Stop further dispatch",
    "compare": "Compare matched trials",
    "reconcile": "Mark abandoned trials unknown",
    "export": "Export a trial with measurements",
}


def described(row):
    """A stored trial with who answered it in place of its whole specification."""
    spec = json.loads(row.pop("spec"))
    return {**row, "answers_from": trial_spec.provider_name(spec)}


def status(w, key):
    rows = w.rows(
        "SELECT id,state,model,hash,cohort,total,finished,score,reason,updated,spec FROM trials WHERE id=?",
        (identifier(key),),
    )
    check(rows, "trial_missing")
    return described(rows[0])


def finish(w, key, state, reason=""):
    if state in ("cancelled", "failed", "unknown"):
        receipt = controller.current(w, key)
        if receipt and receipt["decision"] == "dispatch":
            try:
                controller.decide(w, status(w, key), "cancel")
            except (ValueError, OSError):
                w.emit("rhodes", "orchestra.cancel_failed", key, {})
                reason = reason or "orchestra_cancel_failed"
    w.db.execute(
        "UPDATE trials SET state=?,reason=?,updated=? WHERE id=?",
        (state, reason, time.time(), key),
    )
    w.emit("rhodes", "trial." + state, key, {"reason": reason})
    return status(w, key)


def execute(w, op, a):
    if op in journal.OPERATIONS:
        return journal.verify(w, op, a)
    w.db.execute("""CREATE TABLE IF NOT EXISTS trials(id TEXT PRIMARY KEY,state TEXT,model TEXT,
                  hash TEXT,cohort TEXT,total INTEGER,finished INTEGER,score REAL,reason TEXT,updated REAL,spec TEXT)""")
    w.db.execute("""CREATE TABLE IF NOT EXISTS traces(trial TEXT,step INTEGER,matched INTEGER,
                 elapsed_ms INTEGER,output_sha TEXT,PRIMARY KEY(trial,step))""")
    w.db.execute(
        "CREATE TABLE IF NOT EXISTS trial_usage(trial TEXT,step INTEGER,provider TEXT,usage TEXT,PRIMARY KEY(trial,step))"
    )
    w.db.execute(
        "CREATE TABLE IF NOT EXISTS decisions(trial TEXT PRIMARY KEY,receipt TEXT)"
    )
    if op == "stream":
        from glyph.projection import rows
        from swift.projection import points
        from temper.projection import transitions

        cursor = int(a.get("after", 0))
        check(cursor >= 0, "invalid_cursor")
        events = transitions(w.dispatch("rhodes", "events", a, False), cursor)
        return {
            "cursor": events[-1]["seq"] if events else cursor,
            "events": events,
            "measurements": rows(events),
            "latency_ms": points(events),
        }
    if op == "list":
        rows = w.rows(
            "SELECT id,state,model,total,finished,score,spec FROM trials ORDER BY updated DESC LIMIT 100"
        )
        return [described(row) for row in rows]
    key = identifier(a["id"])
    if op == "preflight":
        return trial_spec.preflight(w, a)
    if op == "submit":
        trial_spec.require_spec(a)
        refused = trial_spec.blocker(w, a)
        check(refused is None, refused)
        if w.db.execute("SELECT 1 FROM trials WHERE id=?", (key,)).fetchone():
            return status(w, key)
        cases, model = a["cases"], a["model"]
        spec, sha = encode(a), trial_spec.spec_digest(a)
        w.db.execute(
            "INSERT INTO trials VALUES(?,?,?,?,?,?,0,NULL,'',?,?)",
            (key, "running", model, sha, trial_spec.cohort(a), len(cases), time.time(), spec),
        )
        w.emit(
            "rhodes",
            "trial.started",
            key,
            {"total": len(cases), "model": model, "answers_from": trial_spec.provider_name(a)},
        )
        subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(Path(sys.argv[0]).resolve()),
                "--workspace",
                str(w.root),
                "_worker",
                key,
                w.generation("rhodes"),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return status(w, key)
    trial = status(w, key)
    if op == "status":
        return trial
    if op == "replay":
        return controller.decide(w, trial, "replay")
    if op == "cancel":
        return finish(w, key, "cancelled") if trial["state"] == "running" else trial
    if op == "reconcile":
        if trial["state"] == "running" and time.time() - trial["updated"] > 150:
            return finish(w, key, "unknown", "worker_timeout")
        return trial
    if op == "compare":
        other = status(w, a["baseline"])
        for role, group in (("candidate", trial), ("baseline", other)):
            check(group["state"] == "completed", f"{role}_{group['state']}")
        check(trial["cohort"] == other["cohort"], "not_comparable")
        return {
            "baseline": other["score"],
            "candidate": trial["score"],
            "delta": trial["score"] - other["score"],
            "baseline_from": other["answers_from"],
            "candidate_from": trial["answers_from"],
        }
    trace = w.rows(
        "SELECT traces.*,provider,usage FROM traces LEFT JOIN trial_usage USING(trial,step) WHERE trial=? ORDER BY step",
        (key,),
    )
    for t in trace:
        t["usage"] = json.loads(t["usage"] or "null")
    if op == "trace":
        return trace
    receipt = controller.current(w, key)
    return {
        "trial": trial,
        "trace": trace,
        **({"orchestra": receipt} if receipt else {}),
    }


def work(w, key, generation):
    try:
        run_steps(w, key, generation)
    except (ValueError, OSError) as error:
        w.db.rollback()
        w.db.execute("BEGIN IMMEDIATE")
        if status(w, key)["state"] == "running":
            reason = (
                str(error)
                if type(error) is ValueError and str(error).isidentifier()
                else "orchestra_failed"
            )
            finish(w, key, "failed", reason)
        w.db.commit()


def run_steps(w, key, generation):
    w.db.execute("BEGIN IMMEDIATE")
    row = w.db.execute("SELECT spec FROM trials WHERE id=?", (key,)).fetchone()
    w.db.commit()
    spec = json.loads(row[0])
    native = spec.get("orchestrator") == "orchestra"
    step = 0
    while True:
        for phase in ("started", "finished"):
            w.db.execute("BEGIN IMMEDIATE")
            current = status(w, key)
            if current["state"] != "running" or current["finished"] != step:
                if phase == "finished":
                    # The trial ended while the model answered. Its tokens were still used.
                    w.emit("rhodes", "rollout.discarded", key, {"step": step, "usage": usage})
                w.db.commit()
                return
            if w.generation("rhodes") != generation:
                if phase == "finished":
                    w.emit("rhodes", "rollout.discarded", key, {"step": step, "usage": usage})
                finish(w, key, "cancelled", "disabled")
                w.db.commit()
                return
            if phase == "started":
                used = w.rows("SELECT usage FROM trial_usage WHERE trial=? ORDER BY step", (key,))
                if stop := trial_spec.over_limit(spec, [json.loads(row["usage"]) for row in used]):
                    finish(w, key, "failed", stop)
                    w.db.commit()
                    return
                if native:
                    decision = (
                        controller.decide(w, current, "start", total=current["total"])
                        if step == 0
                        else controller.current(w, key)
                    )
                    check(
                        decision
                        and decision["decision"] == "dispatch"
                        and decision["step"] == step
                        and decision["trial_digest"] == current["hash"],
                        "dispatch_denied",
                    )
                    step = decision["step"]
                case = spec["cases"][step]
                w.emit("rhodes", "rollout.started", key, {"step": step})
                w.db.commit()
                start = time.monotonic()
                try:
                    answer, usage = rollout.predict(spec, case)
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    ImportError,
                    subprocess.SubprocessError,
                ) as error:
                    w.db.execute("BEGIN IMMEDIATE")
                    if status(w, key)["state"] == "running":
                        finish(
                            w,
                            key,
                            "failed",
                            str(error)
                            if type(error) == ValueError and str(error).isidentifier()
                            else "runner_error",
                        )
                    w.db.commit()
                    return
            else:
                elapsed = int(1000 * (time.monotonic() - start))
                w.db.execute(
                    "INSERT INTO trial_usage VALUES(?,?,?,?)",
                    (key, step, trial_spec.provider_name(spec), encode(usage)),
                )
                matched = int(answer.strip() == case["expected"].strip())
                w.db.execute(
                    "INSERT INTO traces VALUES(?,?,?,?,?)",
                    (key, step, matched, elapsed, digest(answer.encode())),
                )
                w.db.execute(
                    """UPDATE trials SET finished=finished+1,updated=?,
                 score=(SELECT avg(matched) FROM traces WHERE trial=?) WHERE id=?""",
                    (time.time(), key, key),
                )
                w.emit(
                    "rhodes",
                    "rollout.finished",
                    key,
                    {
                        "step": step,
                        "matched": matched,
                        "elapsed_ms": elapsed,
                        "usage": usage,
                    },
                )
                if native:
                    decision = controller.decide(
                        w,
                        current,
                        "observe",
                        step=step,
                        matched=bool(matched),
                        output_digest=digest(answer.encode()),
                    )
                    next_step = decision["step"]
                else:
                    next_step = step + 1 if step + 1 < len(spec["cases"]) else None
                if next_step is None:
                    finish(w, key, "completed")
                w.db.commit()
                if next_step is None:
                    return
                step = next_step
