"""The Lean program that tries steps at one place of a file, and the lines it writes.

It elaborates the file once, up to the end of one declaration, and keeps what Lean knew at one ``sorry``.
Each step then runs from that same state, so no step sees another. A step is parsed as one tactic or one
term that must use its whole text: it cannot end the proof and begin a command.

Every line is written when its step ends, so a time limit loses only the steps that did not end.
Nothing here is a check. The kernel does not replay a step, and the file is not compiled.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

__all__ = ("PROGRAM", "Place", "Step", "TrialReportError", "decode_lines")

PROGRAM = """\
import Lean
open Lean Elab Meta

namespace SynthNotebookTrial

/-- One goal that the placeholder stands for. -/
structure Place where
  info : ContextInfo
  lctx : LocalContext
  goal : MetaM MVarId

def startsAt (offset : Nat) (stx : Syntax) : Bool :=
  match stx.getPos? with
  | some position => position.byteIdx == offset
  | none => false

def tacticPlace (offset : Nat) (context : ContextInfo) (info : Info) (found : Array Place) : Array Place :=
  match info with
  | .ofTacticInfo item =>
    if item.stx.getKind == ``Lean.Parser.Tactic.tacticSorry && startsAt offset item.stx then
      match item.goalsBefore with
      | goal :: _ => found.push { info := { context with mctx := item.mctxBefore }, lctx := {}, goal := pure goal }
      | [] => found
    else found
  | _ => found

def termPlace (offset : Nat) (context : ContextInfo) (info : Info) (found : Array Place) : Array Place :=
  match info with
  | .ofTermInfo item =>
    match item.expectedType? with
    | some type =>
      if item.stx.getKind == ``Lean.Parser.Term.sorry && startsAt offset item.stx then
        found.push { info := context, lctx := item.lctx, goal := do
          return (← mkFreshExprSyntheticOpaqueMVar (← instantiateMVars type)).mvarId! }
      else found
    | none => found
  | _ => found

def places (trees : PersistentArray InfoTree) (offset : Nat) : Array Place :=
  let gather (select : ContextInfo → Info → Array Place → Array Place) :=
    trees.foldl (fun found tree => tree.foldInfo select found) #[]
  let tactics := gather (tacticPlace offset)
  if tactics.isEmpty then gather (termPlace offset) else tactics

def goalText (goal : MVarId) : MetaM String := do
  return (← ppGoal goal).pretty

/-- Each step has the heartbeats of a declaration of its own. -/
def inPlace (place : Place) (work : MVarId → MetaM α) : IO α :=
  place.info.runMetaM place.lctx <|
    withTheReader Core.Context ({ · with maxHeartbeats := Core.getMaxHeartbeats place.info.options }) <|
      withCurrHeartbeats do
        let goal ← place.goal
        goal.withContext (work goal)

/-- Axioms below a term, read only through what the staged files declare. -/
def ownAxioms (staged : List Name) (proof : Expr) : CoreM (Array Name) := do
  let env ← getEnv
  let mut seen : NameSet := {}
  let mut stack := proof.getUsedConstants
  let mut found := #[]
  while !stack.isEmpty do
    let name := stack.back!
    stack := stack.pop
    if seen.contains name then continue
    seen := seen.insert name
    let some info := env.find? name | continue
    if info matches .axiomInfo _ then found := found.push name
    let own := match env.getModuleIdxFor? name with
      | none => true
      | some index => staged.contains env.header.moduleNames[index.toNat]!
    unless own do continue
    stack := stack ++ info.type.getUsedConstants
    if let some value := info.value? (allowOpaque := true) then
      stack := stack ++ value.getUsedConstants
  return found.qsort Name.lt

inductive Ending where
  | failed (error : String)
  | ended (goals : Array String) (unchanged : Bool) (axioms : Array Name) (recursive : Bool)

def attempt (staged : List Name) (step : Syntax) (goal : MVarId) : MetaM Ending := do
  let before ← goalText goal
  let kept ← Core.getMessageLog
  Core.resetMessageLog
  let result ← tryCatchRuntimeEx
    (do
      let left ← (Tactic.run goal (Tactic.evalTactic step *> Term.synthesizeSyntheticMVarsNoPostponing)).run'
      return Except.ok left)
    (fun error => return Except.error (← error.toMessageData.toString))
  let errors := (← Core.getMessageLog).toList.filter (·.severity == .error)
  Core.setMessageLog kept
  let left ← match errors, result with
    | first :: _, _ => return .failed (← first.data.toString)
    | [], .error error => return .failed error
    | [], .ok left => left.filterM fun item => return !(← item.isAssigned)
  if left.isEmpty then
    let proof ← instantiateMVars (mkMVar goal)
    if proof.hasExprMVar then return .failed "the step leaves a term that Lean could not work out"
    let recursive := (← getLCtx).foldl (init := false) fun found item =>
      found || (item.isAuxDecl && proof.containsFVar item.fvarId)
    return .ended #[] false (← ownAxioms staged proof) recursive
  let goals ← left.toArray.mapM goalText
  return .ended goals (goals == #[before]) #[] false

/-- A step is a tactic block, or a proof term that `exact` can take. A closing search has tactics only:
there an unknown one must not read as the name of a term. -/
def parseStep (env : Environment) (closing : Bool) (text : String) : Except String Syntax :=
  match Parser.runParserCategory env `tactic s!"(\\n{text}\\n)" "<step>" with
  | .ok step => .ok step
  | .error error =>
    if closing then .error error else
    match Parser.runParserCategory env `tactic s!"exact (\\n{text}\\n)" "<step>" with
    | .ok step => .ok step
    | .error _ => .error error

def line (out : IO.FS.Handle) (fields : List (String × Json)) : IO Unit := do
  out.putStrLn (Json.mkObj fields).compress
  out.flush

def ending (number : Nat) : Ending → List (String × Json)
  | .failed error => [("step", toJson number), ("failed", toJson error)]
  | .ended goals unchanged axioms recursive =>
    [("step", toJson number), ("goals", toJson goals), ("unchanged", toJson unchanged),
     ("axioms", toJson (axioms.map toString)), ("recursive", toJson recursive)]

/-- The placeholder can stand for several goals, as after `<;>`. A step is tried on each. -/
def tryAll (staged : List Name) (found : Array Place) (step : Syntax) : IO Ending := do
  let mut goals := #[]
  let mut unchanged := true
  let mut axioms := #[]
  let mut recursive := false
  for place in found do
    match ← inPlace place (attempt staged step) with
    | .failed error => return .failed error
    | .ended left same rests itself =>
      goals := goals ++ left
      unchanged := unchanged && same
      axioms := axioms ++ rests.filter (!axioms.contains ·)
      recursive := recursive || itself
  return .ended goals unchanged axioms recursive

unsafe def main (arguments : List String) : IO Unit := do
  let [source, offset, steps, results, stop, modules] := arguments | throw <| .userError "arguments"
  enableInitializersExecution
  let out ← IO.FS.Handle.mk results .write
  let text ← IO.FS.readFile source
  let input := Parser.mkInputContext text "<file>"
  let options := Elab.async.set ({} : Options) false
  let (header, parser, messages) ← Parser.parseHeader input
  let (env, messages) ← processHeader header options messages input
  let command := { Command.mkState env messages options with infoState.enabled := true }
  let state := (← IO.processCommands input parser command).commandState
  let errors ← (state.messages.toList.filter (·.severity == .error)).mapM fun item => do
    return Json.mkObj [("line", toJson item.pos.line), ("text", toJson (← item.data.toString))]
  let mut goals : Array String := #[]
  let mut found := #[]
  for place in places state.infoState.trees offset.toNat! do
    let goal ← inPlace place goalText
    unless goals.contains goal do
      goals := goals.push goal
      found := found.push place
  line out [("goals", toJson goals), ("errors", toJson errors)]
  let some first := found[0]? | return
  let texts ← IO.ofExcept <| (Json.parse (← IO.FS.readFile steps)) >>= fromJson? (α := Array String)
  let staged := (modules.splitOn ",").map (·.toName)
  for number in [0:texts.size] do
    match parseStep first.info.env (stop == "first") texts[number]! with
    | .error error => line out [("step", toJson number), ("unparsed", toJson error)]
    | .ok step =>
      let result ← try tryAll staged found step catch error => pure (.failed (toString error))
      line out (ending number result)
      if let .ended #[] _ axioms _ := result then
        if stop == "first" && !axioms.contains ``sorryAx then return

end SynthNotebookTrial

unsafe def main := SynthNotebookTrial.main
"""


class TrialReportError(ValueError):
    """The program ended without the lines this module defines."""


@dataclass(frozen=True, slots=True)
class Place:
    """What Lean knew at the placeholder. No goals means that Lean did not get there."""

    goals: tuple[str, ...]
    errors: tuple[tuple[int, str], ...]


@dataclass(frozen=True, slots=True)
class Step:
    """How one step ended. ``goals`` is None when Lean gave an error."""

    number: int
    error: str | None
    parsed: bool
    goals: tuple[str, ...] | None
    unchanged: bool
    axioms: tuple[str, ...]
    recursive: bool


def _step(data: Mapping[str, object]) -> Step:
    number = data["step"]
    for key in ("unparsed", "failed"):
        if key in data:
            return Step(number, data[key], key == "failed", None, False, (), False)
    return Step(
        number, None, True, tuple(data["goals"]), data["unchanged"], tuple(data["axioms"]), data["recursive"],
    )


def decode_lines(text: str) -> tuple[Place, tuple[Step, ...]]:
    """The place and the steps that ended. A last line that was cut off is a step that did not end."""
    whole = text[: text.rfind("\n") + 1].splitlines()
    if not whole:
        raise TrialReportError("no line")
    try:
        first, *rest = (json.loads(line) for line in whole)
        place = Place(tuple(first["goals"]), tuple((item["line"], item["text"]) for item in first["errors"]))
        return place, tuple(_step(item) for item in rest)
    except (ValueError, KeyError, TypeError) as exc:
        raise TrialReportError(f"unreadable line: {type(exc).__name__}") from exc
