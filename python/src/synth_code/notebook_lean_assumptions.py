"""Whether the assumptions of a theorem can hold together, read from its compiled type.

A theorem whose hypotheses never hold together is proved and says nothing. The evidence against
that is another theorem, its witness. The program below builds the statement a witness must have
from the theorem's own stored type, and the kernel compares the two. No name or text is trusted.

The statement binds everything the theorem binds, in its order. A value ``x : A`` becomes
``∃ x : A, …``. A hypothesis ``h : P`` becomes ``P ∧ …``, or ``∃ h : P, …`` where the rest
mentions ``h``. An instance argument is a value or a hypothesis like any other. After a last value
stands ``True``. A submitted definition that hides binders at the head of the conclusion is opened;
a library one, such as ``Monotone f``, is the conclusion. Conditions inside a conclusion are not read.

The witness has one universe parameter for each one its statement mentions, in the theorem's order.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

__all__ = (
    "ASSUMPTIONS_PROGRAM",
    "AssumptionState",
    "Assumptions",
    "WitnessReport",
    "WitnessTarget",
    "WitnessVerdict",
    "decode_assumptions",
    "decode_witnesses",
    "stored_assumptions",
    "witness_argument",
)

# Part of the verifier's program, which defines `Loaded`, `NameSet` and `axiomsOf` before it.
ASSUMPTIONS_PROGRAM = """\
/-- Runs out of steps rather than of the time that the check itself needs. -/
def bounded (env : Environment) (act : MetaM α) (options : Options := {}) : IO α := do
  let context : Core.Context :=
    { fileName := "<assumptions>", fileMap := default, options, maxHeartbeats := 200000000 }
  let (found, _) ← act.run'.toIO context { env }
  return found

def eliminates (name : Name) : Bool :=
  name matches .str _ "casesOn" | .str _ "recOn" | .str _ "rec" | .str _ "brecOn"

/-- The binders of a statement, and what stands behind them. -/
partial def binders (own : NameSet) (type : Expr) (found : Array Expr)
    (use : Array Expr → Expr → MetaM α) : MetaM α := do
  match type.consumeMData.headBeta with
  | .forallE name domain body info =>
    Meta.withLocalDecl name.eraseMacroScopes info domain.cleanupAnnotations fun x =>
      binders own (body.instantiate1 x) (found.push x) use
  | .letE _ _ value body _ => binders own (body.instantiate1 value) found use
  | conclusion => do
    if let .const name _ := conclusion.getAppFn then
      if own.contains name || eliminates name then
        let opened ← Meta.whnfCore ((← Meta.delta? conclusion).getD conclusion)
        unless opened == conclusion do return ← binders own opened found use
    use found conclusion

def exists_ (x type rest : Expr) : MetaM Expr := do
  let .lam name domain body _ ← Meta.mkLambdaFVars #[x] rest
    | throwError "unexpected binder"
  return mkApp2 (mkConst ``Exists [← Meta.getLevel type]) type (.lam name domain body .default)

/-- The statement that all of `found` can be had at once, and whether a hypothesis is among it. -/
def together (found : Array Expr) : MetaM (Option Expr × Bool) := do
  let mut rest : Option Expr := none
  let mut assumes := false
  for x in found.reverse do
    let type ← Meta.inferType x
    if ← Meta.isProp type then
      assumes := true
      rest ← match rest with
        | none => pure (some type)
        | some later =>
          if later.containsFVar x.fvarId! then some <$> exists_ x type later
          else pure (some (mkAnd type later))
    else
      rest := some (← exists_ x type (rest.getD (mkConst ``True)))
  return (← rest.mapM instantiateMVars, assumes)

/-- A declared `Inhabited` or `Nonempty` of exactly this type. -/
def declaredValue (type : Expr) : MetaM (Option Expr) := do
  if type.hasFVar || type.hasLevelParam then return none
  let level ← Meta.getLevel type
  let known := (← getEnv).constants.fold (init := none) fun known name info =>
    match known, info.type with
    | none, .app (.const kind [_]) held =>
      if (kind == ``Inhabited || kind == ``Nonempty) && info.levelParams.isEmpty && held == type
      then some (name, kind) else none
    | _, _ => known
  return known.map fun (name, kind) =>
    if kind == ``Inhabited then mkApp2 (mkConst ``Inhabited.default [level]) type (mkConst name)
    else mkApp2 (mkConst ``Classical.choice [level]) type (mkConst name)

/-- Some value of a type, for the plain cases. Finding none says nothing. -/
partial def someValue (type : Expr) (depth : Nat) : MetaM (Option Expr) := do
  let .succ depth := depth | return none
  match ← Meta.whnf type with
  | .forallE name domain body info =>
    Meta.withLocalDecl name info domain fun x => do
      let some value ← someValue (body.instantiate1 x) depth | return none
      return some (← Meta.mkLambdaFVars #[x] value)
  | .sort .zero => return some (mkConst ``True)
  | .sort (.succ level) => return some (mkConst ``PUnit [.succ level])
  | reduced => do
    let .const name levels := reduced.getAppFn | return none
    let some (.inductInfo induct) := (← getEnv).constants.find? name | return none
    for ctor in induct.ctors do
      let mut value := mkAppN (mkConst ctor levels) (reduced.getAppArgs.extract 0 induct.numParams)
      let mut kind ← Meta.whnf (← Meta.inferType value)
      let mut whole := true
      while whole && kind.isForall do
        match ← someValue kind.bindingDomain! depth with
        | none => whole := false
        | some field =>
          kind ← Meta.whnf (kind.bindingBody!.instantiate1 field)
          value := .app value field
      if whole && (← Meta.isDefEq kind reduced) then return some value
    declaredValue type

partial def proveInhabited (statement : Expr) : MetaM (Option Expr) := do
  if statement.isConstOf ``True then return some (mkConst ``True.intro)
  let mkApp2 (.const ``Exists [level]) type body := statement | return none
  let some value ← someValue type 6 | return none
  let some rest ← proveInhabited (body.beta #[value]) | return none
  return some (mkApp4 (mkConst ``Exists.intro [level]) type body value rest)

/-- Whether the kernel accepts the values that were found, on standard axioms alone. -/
def inhabited (env : Environment) (levels : List Name) (statement : Expr) : IO Bool := do
  let some value ← bounded env (proveInhabited statement) | return false
  let name := `SynthNotebookVerifier.values
  let next ← env.replay (({} : Constants).insert name
    (.thmInfo { name, levelParams := levels, type := statement, value }))
  return (← axiomsOf next name).all [``propext, ``Classical.choice, ``Quot.sound].contains

/-- What a theorem assumes, and the statement that it can all be had at once. -/
structure Assumed where
  state : String
  levels : List Name := []
  statement : Option Expr := none

def assumed (theorem_ : Loaded) : IO Assumed := do
  let (statement, assumes, contradicts) ← bounded theorem_.env <|
    binders theorem_.own theorem_.info.type #[] fun found conclusion => do
      let (statement, assumes) ← together found
      return (statement, assumes, conclusion.isConstOf ``False)
  let some type := statement | return { state := "none" }
  let used := (collectLevelParams {} type).params
  let levels := theorem_.info.levelParams.filter used.contains
  let state ←
    if assumes then pure (if contradicts then "contradiction" else "hypotheses")
    else
      let plain ← (inhabited theorem_.env levels type).toBaseIO
      pure (if plain matches .ok true then "inhabited" else "domain")
  return { state, levels, statement }

/-- Text that Lean reads back: every binder has its type and every number its own. -/
def spelled (env : Environment) (type : Expr) : IO String := do
  let options : Options := ({} : Options).setBool `pp.funBinderTypes true
    |>.setBool `pp.numericTypes true |>.setBool `pp.fieldNotation false
    |>.setBool `pp.deepTerms true |>.setBool `pp.proofs true
    |>.set `pp.maxSteps (100000 : Nat)
  return (← bounded env (Meta.ppExpr type) options).pretty

def assumptionsJson (theorem_ : Loaded) : IO Json := do
  let read : IO Json := do
    let found ← assumed theorem_
    let text ← found.statement.mapM (spelled theorem_.env)
    return Json.mkObj [("state", toJson found.state), ("statement", toJson text),
      ("reason", Json.null)]
  match ← read.toBaseIO with
  | .ok found => return found
  | .error error => return Json.mkObj [("state", toJson "unread"), ("statement", Json.null),
      ("reason", toJson (toString error))]

/-- Whether `witness` states exactly that the assumptions of the named theorem can hold. -/
def witnessJson (staged : List (Name × ModuleData)) (witness : Loaded) (argument : String) :
    IO Json := do
  let [module, target] := argument.splitOn "="
    | throw <| .userError s!"malformed theorem {argument}"
  let answer (verdict : String) (statement reason : Option String := none) : Json :=
    Json.mkObj [("module", toJson module), ("name", toJson target), ("verdict", toJson verdict),
      ("statement", toJson statement), ("reason", toJson reason)]
  let some (_, data) := staged.find? (·.1 == module.toName) | return answer "no_theorem"
  let #[name] := data.constNames.filter fun name =>
      (privateToUserName? name).getD name == target.toName
    | return answer "no_theorem"
  let some (.thmInfo info) := witness.env.constants.find? name | return answer "no_theorem"
  let compare : IO Json := do
    let found ← assumed { witness with name, info }
    let some required := found.statement | return answer "not_needed"
    let text ← spelled witness.env required
    unless found.levels.length == witness.info.levelParams.length do
      return answer "universes_differ" text
    let type := witness.info.type.instantiateLevelParams witness.info.levelParams
      (found.levels.map mkLevelParam)
    match Kernel.isDefEq witness.env {} type required with
    | .ok true => return answer "holds" text
    | .ok false => return answer "statement_differs" text
    | .error _ => return answer "unread" text (some "the kernel gave up on the comparison")
  match ← compare.toBaseIO with
  | .ok found => return found
  | .error error => return answer "unread" none (some (toString error))
"""


class AssumptionState(StrEnum):
    """What the compiled type of a theorem says of its assumptions."""

    # It binds nothing, so there is nothing to assume.
    NONE = "none"
    # It has no hypothesis, and values to speak about were found.
    INHABITED = "inhabited"
    # It has no hypothesis, but may speak about an empty type.
    DOMAIN = "domain"
    HYPOTHESES = "hypotheses"
    # It proves ``False``: its assumptions never hold together, and that is what it says.
    CONTRADICTION = "contradiction"
    UNREAD = "unread"


class WitnessVerdict(StrEnum):
    HOLDS = "holds"
    STATEMENT_DIFFERS = "statement_differs"
    UNIVERSES_DIFFER = "universes_differ"
    NOT_NEEDED = "not_needed"
    NO_THEOREM = "no_theorem"
    UNREAD = "unread"


@dataclass(frozen=True, slots=True)
class Assumptions:
    """``statement`` is what a witness must prove, or None where the theorem binds nothing or was not read."""

    state: AssumptionState
    statement: str | None = None
    reason: str | None = None

    def to_record(self) -> dict[str, str | None]:
        return {"state": str(self.state), "statement": self.statement, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class WitnessTarget:
    """The theorem that a checked declaration is the witness of."""

    file: str
    name: str


@dataclass(frozen=True, slots=True)
class WitnessReport:
    module: str
    name: str
    verdict: WitnessVerdict
    statement: str | None
    reason: str | None

    @property
    def detail(self) -> str:
        parts = (f"witness of {self.name}: {self.verdict}", self.reason,
                 f"expected {self.statement}" if self.statement is not None else None)
        return "\n".join(part for part in parts if part)


_ASSUMED = {"state", "statement", "reason"}
_WITNESS = {"module", "name", "verdict", "statement", "reason"}


def witness_argument(module: str, name: str) -> str:
    return f"--witness-of={module}={name}"


def _fields(data: object, expected: set[str], optional: set[str]) -> Mapping[str, str | None]:
    if not isinstance(data, dict) or set(data) != expected:
        raise ValueError("unexpected assumption fields")
    if not all(isinstance(value, str) or value is None and key in optional for key, value in data.items()):
        raise ValueError("unexpected assumption types")
    return data


def decode_assumptions(data: object) -> Assumptions:
    """Raises ``ValueError`` for anything the program does not print."""
    found = _fields(data, _ASSUMED, {"statement", "reason"})
    return Assumptions(AssumptionState(found["state"]), found["statement"], found["reason"])


def decode_witnesses(data: object) -> tuple[WitnessReport, ...]:
    """Raises ``ValueError`` for anything the program does not print."""
    if not isinstance(data, list):
        raise ValueError("unexpected witness types")  # noqa: TRY004 - the caller refuses the whole report by one type
    rows = (_fields(item, _WITNESS, {"statement", "reason"}) for item in data)
    return tuple(WitnessReport(**{**row, "verdict": WitnessVerdict(row["verdict"])}) for row in rows)


def stored_assumptions(record: Mapping) -> Assumptions | None:
    """What a stored check says, or None for a check from before assumptions were read."""
    return decode_assumptions(record["assumptions"]) if "assumptions" in record else None
