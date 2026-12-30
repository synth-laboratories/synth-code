"""Separate kernel replay of freshly compiled modules.

The program below never imports the submitted modules. It reads their compiled data, sends
every declaration through the kernel on top of the compiled libraries, and walks the target's
dependencies for axioms. Notation, names and messages from the submission therefore cannot
change what it reports, and a declaration the kernel did not accept cannot pass.

Given a reference, it also compares the two stored statements and every submitted constant
they rest on. Equal text is not enough: a submission can redefine a name the text uses.

What the target assumes, and whether it is the witness of another theorem, is read by the part of
the program in ``notebook_lean_assumptions``.

With ``--shape FILE`` it also writes the stored statement as rows of data, so that another
kernel's input can be compared with it.

The program ends normally both when it reports and when the kernel refuses, and says which. Any
other ending means that nothing was established.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .notebook_lean_assumptions import (
    ASSUMPTIONS_PROGRAM,
    Assumptions,
    WitnessReport,
    decode_assumptions,
    decode_witnesses,
)

__all__ = (
    "PROGRAM",
    "KernelRefusal",
    "KernelReport",
    "NoTarget",
    "ReferenceReport",
    "VerifierError",
    "decode_report",
)

_REPLAY_PROGRAM = """\
import Lean.Replay
import Lean.Data.Json
import Lean.Meta
import Lean.PrettyPrinter
open Lean

namespace SynthNotebookVerifier

abbrev Constants := Std.HashMap Name ConstantInfo

/-- Two modules may each derive the same helper. Lean accepts that only for equal ones. -/
def interchangeable (known info : ConstantInfo) : Bool :=
  known.type == info.type && known.levelParams == info.levelParams &&
  match known, info with
  | .thmInfo _, .thmInfo _ => true
  | .defnInfo a, .defnInfo b => a.value == b.value
  | _, _ => false

def addModule (env : Environment) (data : ModuleData) : IO Environment := do
  let mut fresh : Constants := {}
  for name in data.constNames, info in data.constants do
    match env.constants.find? name with
    | some known =>
      unless interchangeable known info do
        throw <| .userError s!"conflicting declaration {name}"
    | none => fresh := fresh.insert name info
  env.replay fresh

partial def axiomsOf (env : Environment) (root : Name) : IO (Array Name) := do
  let mut seen : NameSet := {}
  let mut stack : Array Name := #[root]
  let mut found : Array Name := #[]
  while !stack.isEmpty do
    let name := stack.back!
    stack := stack.pop
    if seen.contains name then continue
    seen := seen.insert name
    let some info := env.constants.find? name | throw <| .userError s!"missing constant {name}"
    if info matches .axiomInfo _ then found := found.push name
    for used in info.type.getUsedConstants do
      unless seen.contains used do stack := stack.push used
    if let some value := info.value? (allowOpaque := true) then
      for used in value.getUsedConstants do
        unless seen.contains used do stack := stack.push used
    if let .inductInfo induct := info then stack := stack ++ induct.ctors.toArray
  return found.qsort Name.lt

/-- Declarations that hold a placeholder, whether or not the target rests on them. -/
def unfinished (staged : List (Name × ModuleData)) : Array Name := Id.run do
  let mut found := #[]
  for (_, data) in staged do
    for name in data.constNames, info in data.constants do
      let value := (info.value? (allowOpaque := true)).map (·.getUsedConstants)
      if (info.type.getUsedConstants ++ value.getD #[]).contains ``sorryAx then
        found := found.push name
  return found.qsort Name.lt

def statement (env : Environment) (type : Expr) : IO String := do
  let context : Core.Context := { fileName := "<verifier>", fileMap := default, maxHeartbeats := 0 }
  let (format, _) ← (Meta.ppExpr type).run'.toIO context { env }
  return format.pretty

/-- Everything a compiled file declares. A `module` file keeps its proofs in a private part; its
public part states a theorem as an axiom, so the public part alone is never replayed. -/
def readWhole (file : String) : IO ModuleData := do
  let shown := (← readModuleData file).1
  unless shown.isModule do return shown
  let parts ← readModuleDataParts #[file, file ++ ".server", file ++ ".private"]
  let some (whole, _) := parts.back? | throw <| .userError s!"no private part of {file}"
  let held : NameSet := whole.constNames.foldl .insert {}
  unless shown.constNames.all held.contains do
    throw <| .userError s!"the private part of {file} is not whole"
  return whole

def parseStaged (argument : String) : IO (Name × ModuleData) := do
  let [name, file] := argument.splitOn "=" | throw <| .userError s!"malformed module {argument}"
  return (name.toName, ← readWhole file)

/-- One theorem, the libraries and staged modules below it, and what those modules declare. -/
structure Loaded where
  env : Environment
  name : Name
  info : TheoremVal
  own : NameSet

/-- Why there is no theorem to report on. Without a target the kernel has refused nothing. -/
inductive NoTheorem where
  | refused (reason : String)
  | target (reason : String)

/-- Anything thrown says nothing about the submitted modules. -/
def load (staged : List (Name × ModuleData)) (target : String) :
    IO (Except NoTheorem Loaded) := do
  let some (_, last) := staged.getLast? | throw <| .userError "missing module"
  let names := staged.map (·.1)
  let mut imports : Array Import := #[]
  for (_, data) in staged do
    for item in data.imports do
      unless names.contains item.module || imports.any (·.module == item.module) do
        imports := imports.push item
  let mut env ← importModules imports {} (trustLevel := 0)
  for (_, data) in staged do
    match ← (addModule env data).toBaseIO with
    | .ok next => env := next
    | .error error => return .error (.refused (toString error))
  let matching := last.constNames.filter fun name =>
    (privateToUserName? name).getD name == target.toName
  let #[name] := matching
    | return .error (.target s!"expected one declaration named {target}")
  let some (.thmInfo info) := env.constants.find? name
    | return .error (.target s!"{target} is not a theorem")
  let own := staged.foldl (fun found (_, data) => data.constNames.foldl .insert found) {}
  return .ok { env, name, info, own }

def sameConstant (expected found : ConstantInfo) : Bool :=
  expected.levelParams == found.levelParams && expected.type == found.type &&
  match expected, found with
  | .thmInfo _, .thmInfo _ | .axiomInfo _, .axiomInfo _ => true
  | .defnInfo a, .defnInfo b => a.value == b.value
  | .opaqueInfo a, .opaqueInfo b => a.value == b.value
  | .inductInfo a, .inductInfo b => a.numParams == b.numParams && a.ctors == b.ctors
  | .ctorInfo a, .ctorInfo b => a.induct == b.induct && a.cidx == b.cidx
  | .recInfo a, .recInfo b => a.all == b.all
  | _, _ => false

/-- First thing the two statements disagree on, reading through definitions but not proofs. -/
partial def difference (expected found : Loaded) : IO (Option Name) := do
  let levels := found.info.levelParams.map mkLevelParam
  let type := expected.info.type.instantiateLevelParams expected.info.levelParams levels
  unless expected.info.levelParams.length == levels.length && type == found.info.type do
    return some found.name
  let mut seen : NameSet := {}
  let mut stack := type.getUsedConstants
  while !stack.isEmpty do
    let name := stack.back!
    stack := stack.pop
    if seen.contains name then continue
    seen := seen.insert name
    unless expected.own.contains name || found.own.contains name do continue
    let some a := expected.env.constants.find? name | return some name
    let some b := found.env.constants.find? name | return some name
    unless expected.own.contains name && found.own.contains name && sameConstant a b do
      return some name
    stack := stack ++ a.type.getUsedConstants
    unless a matches .thmInfo _ do
      if let some value := a.value? (allowOpaque := true) then
        stack := stack ++ value.getUsedConstants
    if let .inductInfo induct := a then stack := stack ++ induct.ctors.toArray
  return none

/-- Rows of a stored statement. A row names an earlier one by its place, as `[place]`. -/
structure Rows where
  all : Array Json := #[]
  known : Std.HashMap String Nat := {}
  read : Std.HashMap Expr Json := {}

abbrev Shaping := StateM Rows

def row (cells : Array Json) : Shaping Json := do
  let json := Json.arr cells
  let key := json.compress
  if let some place := (← get).known[key]? then return .arr #[toJson place]
  let place := (← get).all.size
  modify fun rows => { rows with all := rows.all.push json, known := rows.known.insert key place }
  return .arr #[toJson place]

def nameShape : Name → Shaping Json
  | .anonymous => row #["anonymous"]
  | .str parent text => do row #["str", ← nameShape parent, text]
  | .num parent number => do row #["num", ← nameShape parent, toString number]

def levelShape : Level → Shaping Json
  | .zero => row #["zero"]
  | .succ a => do row #["succ", ← levelShape a]
  | .max a b => do row #["max", ← levelShape a, ← levelShape b]
  | .imax a b => do row #["imax", ← levelShape a, ← levelShape b]
  | .param name => do row #["param", ← nameShape name]
  | .mvar _ => row #["open"]

/-- Names of bound variables and notes for the elaborator are no part of a statement. -/
partial def exprShape (expr : Expr) : Shaping Json := do
  if let some place := (← get).read[expr]? then return place
  let place ← match expr with
    | .bvar index => row #["bvar", toString index]
    | .sort level => do row #["sort", ← levelShape level]
    | .const name levels => do
      row ((#["const", ← nameShape name] : Array Json) ++ (← levels.toArray.mapM levelShape))
    | .app function argument => do row #["app", ← exprShape function, ← exprShape argument]
    | .lam _ type body _ => do row #["lam", ← exprShape type, ← exprShape body]
    | .forallE _ type body _ => do row #["forall", ← exprShape type, ← exprShape body]
    | .letE _ type value body _ => do
      row #["let", ← exprShape type, ← exprShape value, ← exprShape body]
    | .proj name index of => do row #["proj", ← nameShape name, toString index, ← exprShape of]
    | .lit (.natVal number) => row #["nat", toString number]
    | .lit (.strVal text) => row #["string", text]
    | .mdata _ inner => exprShape inner
    | .fvar _ | .mvar _ => row #["open"]
  modify fun rows => { rows with read := rows.read.insert expr place }
  return place

/-- The stored statement as data, for a reader that cannot load compiled modules. Its last row
is the theorem: its name, its type and its universe parameters. -/
def shape (found : Loaded) : Json :=
  let make : Shaping Json := do
    let levels ← found.info.levelParams.toArray.mapM nameShape
    let head : Array Json := #["theorem", ← nameShape found.name, ← exprShape found.info.type]
    row (head ++ levels)
  let (_, rows) := make.run {}
  Json.mkObj [("name", toJson (toString found.name)), ("rows", .arr rows.all)]

"""

_MAIN_PROGRAM = """
def main (arguments : List String) : IO Unit := do
  let (shapeFile, arguments) := match arguments with
    | "--shape" :: file :: rest => (some file, rest)
    | _ => (none, arguments)
  let target :: rest := arguments | throw <| .userError "missing target"
  let (theorems, modules) := rest.partition (·.startsWith "--witness-of=")
  let (submitted, rest) := modules.span (· != "--reference")
  let staged ← submitted.mapM parseStaged
  let found ← match ← load staged target with
    | .ok found => pure found
    | .error cause => do
      let (key, reason) := match cause with
        | .refused reason => ("refused", reason)
        | .target reason => ("no_target", reason)
      IO.println <| Json.compress <| Json.mkObj [(key, toJson reason)]
      return
  let reference ← match rest with
    | [] => pure Json.null
    | _ :: modules => do
      let .ok expected ← load (← modules.mapM parseStaged) target
        | throw <| .userError "the reference has no theorem to compare with"
      pure <| Json.mkObj [
        ("statement", toJson (← statement expected.env expected.info.type)),
        ("difference", toJson ((← difference expected found).map toString))]
  if let some file := shapeFile then IO.FS.writeFile file (shape found).compress
  IO.println <| Json.compress <| Json.mkObj [
    ("assumptions", ← assumptionsJson found),
    ("axioms", toJson ((← axiomsOf found.env found.name).map toString)),
    ("private", toJson (isPrivateName found.name)),
    ("reference", reference),
    ("statement", toJson (← statement found.env found.info.type)),
    ("unfinished", toJson ((unfinished staged).map toString)),
    ("witness_of", Json.arr (← theorems.toArray.mapM fun argument =>
      witnessJson staged found (toString (argument.drop "--witness-of=".length))))]

end SynthNotebookVerifier

def main := SynthNotebookVerifier.main
"""

PROGRAM = _REPLAY_PROGRAM + ASSUMPTIONS_PROGRAM + _MAIN_PROGRAM

_REPORT_FIELDS = {"assumptions", "axioms", "private", "reference", "statement", "unfinished", "witness_of"}


class VerifierError(ValueError):
    """The replay finished without the report this module defines."""

    code = "lean_kernel_report_invalid"


@dataclass(frozen=True, slots=True)
class ReferenceReport:
    """The reference's stored statement, and the first constant that differs from it, if any."""

    statement: str
    difference: str | None


@dataclass(frozen=True, slots=True)
class KernelReport:
    axioms: tuple[str, ...]
    private: bool
    statement: str
    reference: ReferenceReport | None
    # Submitted declarations with a placeholder. The target need not rest on them.
    unfinished: tuple[str, ...]
    assumptions: Assumptions
    # One answer for each theorem that the target was said to be the witness of.
    witness_of: tuple[WitnessReport, ...] = ()


@dataclass(frozen=True, slots=True)
class KernelRefusal:
    """The kernel read the submitted modules and refused them."""

    reason: str


@dataclass(frozen=True, slots=True)
class NoTarget:
    """The submitted modules hold no theorem of the requested name, so none was judged."""

    reason: str


_NO_THEOREM = {"refused": KernelRefusal, "no_target": NoTarget}


def _decode_reference(data: object) -> ReferenceReport | None:
    if data is None:
        return None
    if not isinstance(data, dict) or set(data) != {"statement", "difference"}:
        raise VerifierError(f"{VerifierError.code}: unexpected reference fields")
    statement, difference = data["statement"], data["difference"]
    if not isinstance(statement, str) or not isinstance(difference, str | None):
        raise VerifierError(f"{VerifierError.code}: unexpected reference types")
    return ReferenceReport(statement, difference)


def _names(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise VerifierError(f"{VerifierError.code}: unexpected types")
    return tuple(value)


def decode_report(output: str) -> KernelReport | KernelRefusal | NoTarget:
    """Decode the last line of a replay that exited cleanly."""
    lines = output.strip().split("\n")
    try:
        data = json.loads(lines[-1])
    except ValueError as exc:
        raise VerifierError(f"{VerifierError.code}: not JSON") from exc
    if isinstance(data, dict) and len(data) == 1:
        key, reason = next(iter(data.items()))
        if key in _NO_THEOREM and isinstance(reason, str):
            return _NO_THEOREM[key](reason)
    if not isinstance(data, dict) or set(data) != _REPORT_FIELDS:
        raise VerifierError(f"{VerifierError.code}: unexpected fields")
    private, statement = data["private"], data["statement"]
    if not isinstance(private, bool) or not isinstance(statement, str):
        raise VerifierError(f"{VerifierError.code}: unexpected types")
    try:
        assumptions, witness_of = decode_assumptions(data["assumptions"]), decode_witnesses(data["witness_of"])
    except ValueError as exc:
        raise VerifierError(f"{VerifierError.code}: {exc}") from exc
    return KernelReport(
        axioms=_names(data["axioms"]),
        private=private,
        statement=statement,
        reference=_decode_reference(data["reference"]),
        unfinished=_names(data["unfinished"]),
        assumptions=assumptions,
        witness_of=witness_of,
    )
