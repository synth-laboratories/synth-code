"""Tutor turn handling ported from Rune scripts/proof-tutor/tutor.py."""

from __future__ import annotations

import re
import subprocess
import time

from .rune_coach import STAGES

__all__ = ["exchange", "phase"]


def _normalize(text):
    return re.sub(r"[^\w]+", " ", text.casefold()).strip()


def record_tutor_mistake(messages, issue, origin):
    if not isinstance(issue, dict):
        return None
    number = issue.get("turn")
    if type(number) is not int or not 1 <= number <= len(messages):
        return None
    if messages[number - 1]["role"] != "tutor":
        return None
    if not all(
        isinstance(issue.get(k), str) and issue[k].strip() for k in ("problem", "correction")
    ):
        return None
    return {
        "turn": number,
        "problem": issue["problem"],
        "correction": issue["correction"],
        "origin": origin,
    }


def phase(state):
    return state.get("mastery", "study")


def update_mastery(state, reader, result, challenged):
    grade = reader.get("assessment")
    if not grade:
        return
    if grade["verdict"] != "correct":
        state["mastery"] = "counterfactual" if challenged else "study"
        return
    if challenged and phase(state) == "counterfactual" and result.get("transfer") is True:
        state["mastery"] = "mastered"
        reader["passed_counterfactual"] = True
    elif (
        phase(state) == "study" and reader["mode"] == "Discuss" and result.get("teachback") is True
    ):
        state["mastery"] = "counterfactual"
        reader["passed_teachback"] = True


def exchange(state, answer, page, flag, mode, *, document, references, ask, revise):
    messages = state["messages"]
    latex = document
    now = int(time.time())
    issue = None
    if flag is not None:
        issue = record_tutor_mistake(
            messages,
            {
                "turn": flag,
                "problem": answer,
                "correction": "Reader flag awaiting review",
            },
            "Reader",
        )
        if not issue:
            raise ValueError("Invalid flag")
    payload = {
        "latex": latex,
        "references": references,
        "page": page,
        "mode": mode,
        "mastery_phase": phase(state),
        "history": [dict(turn=i + 1, **m) for i, m in enumerate(messages)],
        "changes": [r["description"] for r in state["revisions"]],
        "reader": answer
        or (
            "Review the prior turns. No new reader answer."
            if mode == "retrospective"
            else "Start the walkthrough."
        ),
        "flagged_turn": flag,
    }
    try:
        result = ask(payload)
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired):
        if not issue:
            raise
        messages.append(
            {
                "role": "reader",
                "text": answer,
                "page": page,
                "at": now,
                "mistakes": [issue],
            }
        )
        return
    if mode == "retrospective":
        for item in result.get("prior_grades", []):
            n = item["turn"]
            if not 1 <= n <= len(messages) or messages[n - 1]["role"] != "reader":
                continue
            if item["verdict"] in ("correct", "incorrect", "partial"):
                messages[n - 1]["assessment"] = {
                    "verdict": item["verdict"],
                    "reason": item["reason"],
                    "quote": item.get("quote", ""),
                    "retrospective": True,
                }
    mistakes = []
    for item in result.get("record_tutor_mistake") or []:
        entry = record_tutor_mistake(messages, item, "Tutor")
        if entry and entry not in mistakes:
            mistakes.append(entry)
    if answer:
        reader = {
            "role": "reader",
            "text": answer,
            "page": page,
            "at": now,
            "mode": mode,
        }
        assessment = result.get("assessment")
        if issue:
            issue["correction"] = "Reader report"
            reader["mistakes"] = [issue]
        elif (
            mode in ("Discuss", "Recall")
            and isinstance(assessment, dict)
            and assessment.get("verdict") in ("correct", "partial", "incorrect")
            and isinstance(assessment.get("reason"), str)
        ):
            quote = assessment.get("quote")
            reader["assessment"] = {
                "verdict": assessment["verdict"],
                "reason": assessment["reason"],
                "quote": quote if isinstance(quote, str) and quote in answer else "",
            }
            if assessment["verdict"] == "correct" and not (
                result.get("sound") is True and result.get("complete") is True
            ):
                reader["assessment"]["verdict"] = "partial"
                reader["assessment"]["reason"] = "A complete, sound derivation was not verified."
        update_mastery(state, reader, result, mode == "Recall")
        messages.append(reader)
    reply = {
        "role": "tutor",
        "text": result["reply"],
        "page": page,
        "at": int(time.time()),
        "mistakes": mistakes,
    }
    if mode == "Command" and answer == "Counterfactual":
        change = result.get("changed_assumption")
        if not isinstance(change, str) or change.strip().lower() in ("", "null", "none"):
            raise ValueError("Missing changed assumption")
        reply["challenge"] = change.strip()
        if any(
            _normalize(m.get("challenge", "")) == _normalize(change)
            or _normalize(m["text"]) == _normalize(reply["text"])
            for m in messages
            if m.get("challenge")
        ):
            raise ValueError("Rune did not generate a fresh counterfactual")
    skills = result.get("skills")
    if (
        (mode in ("Discuss", "Recall") or (mode == "Command" and answer == "show progress"))
        and isinstance(skills, list)
        and len(skills) == len(STAGES)
        and all(
            isinstance(skill, dict)
            and isinstance(skill.get("name"), str)
            and 0 < len(skill["name"].strip()) <= 100
            and type(skill.get("level")) is int
            and 0 <= skill["level"] <= 5
            for skill in skills
        )
        and tuple(skill["name"] for skill in skills) == STAGES
    ):
        reply["skills"] = [
            {
                "name": s["name"].strip(),
                "level": min(s["level"], 5 if phase(state) == "mastered" else 4),
                "focus": s.get("focus") is True,
            }
            for s in skills
        ]
    if isinstance(result.get("lesson"), str):
        reply["lesson"] = result["lesson"]
    messages.append(reply)
    if result.get("edit") and mode == "Revise":
        try:
            revision = revise(latex, result["edit"])
            revision.update(turn=len(messages), at=int(time.time()))
            state["revisions"].append(revision)
            reply["revision"] = len(state["revisions"])
        except (
            KeyError,
            ValueError,
            TypeError,
            OSError,
            RuntimeError,
            subprocess.TimeoutExpired,
        ) as error:
            reply["edit_error"] = str(error)[:900]
            reply["proposed"] = result["edit"]
    elif mode == "Revise":
        reply["edit_error"] = "No replacement proposed"
