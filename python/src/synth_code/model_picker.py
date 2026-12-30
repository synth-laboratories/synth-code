"""Per-agent model selection for the attached run."""

from __future__ import annotations

import enum
import json
from functools import partial
from pathlib import Path

from . import slash, subscriptions
from .fault_words import why


def _account_models():
    mod = globals().get("account_models")
    if mod is None:
        from . import account_models as mod

        globals()["account_models"] = mod
    return mod


def _model_refresh():
    mod = globals().get("model_refresh")
    if mod is None:
        from . import model_refresh as mod

        globals()["model_refresh"] = mod
    return mod


def _side_agents_preference():
    mod = globals().get("side_agents_preference")
    if mod is None:
        from . import side_agents_preference as mod

        globals()["side_agents_preference"] = mod
    return mod


def __getattr__(name: str):
    if name == "account_models":
        return _account_models()
    if name == "model_refresh":
        return _model_refresh()
    if name == "side_agents_preference":
        return _side_agents_preference()
    if name == "projected_core_refusal":
        from .core_eligibility import projected_core_refusal

        globals()[name] = projected_core_refusal
        return projected_core_refusal
    if name in ("Remedy", "unknown_model"):
        from . import model_list_view

        value = getattr(model_list_view, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_AGENT_NAMES = {
    "core": "Core",
    "side": "Side agents",
    "advisor": "Advisor",
    "manager": "Manager",
    "visualizer": "Visualizer",
}


QUEUED_NOTE = "queued — applies at next compaction"
UNREPORTED_NOTE = "sent — the daemon did not report when it applies"


def format_provider_label(provider_id: str) -> str:
    """Use the shared provider labels when reporting a sign-in refusal."""
    from .model_ui import picker_types

    return picker_types.format_provider_label(provider_id)


class SettingsOutcome(enum.Enum):
    """What Core did with a model or effort change (`ModelReceipt.settings`)."""

    QUEUED = "queued"
    NEXT_TURN = "next_turn"
    UNCHANGED = "unchanged"
    APPLIED = "applied"
    NO_THREAD = "no_thread"
    # Core accepted the change but named no outcome this client knows (an older or newer daemon).
    UNREPORTED = "unreported"

    @classmethod
    def of(cls, receipt: dict) -> SettingsOutcome:
        """The accepted change's outcome; an absent or unknown value is UNREPORTED, never a failure."""
        try:
            return cls(receipt.get("settings"))
        except ValueError:
            return cls.UNREPORTED


def agent_name(role):
    return _AGENT_NAMES.get(role, role)


def configured_binding(role, provider, models, *, persisted=()):
    """Resolve the configured `(model, effort, catalog_details)` for `(role, provider)`."""
    sap = _side_agents_preference()
    if provider in sap.SIDE_MODEL_PROVIDERS and role in (
        "side",
        *sap.SIDE_AGENT_ROLES,
    ):
        resolved = sap.resolve_side_model_binding(
            role, provider, run_models=models, persisted=persisted
        )
        details = subscriptions.available_models(provider).get(resolved.model, {})
        effort = resolved.effort or details.get("default")
        return resolved.model, effort, details
    selection = models.get((role, provider))
    if (not selection or not selection.get("model")) and role in sap.SIDE_AGENT_ROLES:
        selection = models.get(("side", provider), {})
    selection = selection or {}
    model = selection.get("model")
    details = {}
    if provider in sap.SIDE_MODEL_PROVIDERS:
        catalog = subscriptions.available_models(provider)
        model = model or next(iter(catalog))
        details = catalog.get(model, {})
    effort = selection.get("effort") or details.get("default")
    return model, effort, details


def model_binding(role, provider, models, service_tiers, capabilities, *, persisted=()):
    model, effort, details = configured_binding(role, provider, models, persisted=persisted)
    tier = service_tiers.get((role, provider, model or provider))
    return slash.binding_detail(
        provider,
        model,
        effort,
        subscriptions.preview_tier(tier, details),
        show_provider=False,
    )


class PickerStep(enum.StrEnum):
    AGENT = "agent"
    MODEL = "model"
    EFFORT = "effort"


class ModelPicker:
    def __init__(self, client, submit, arguments, workspace=None, *, state_dir=None, read_models=None, across=False):
        """ACROSS lists the models of every signed-in account for Core, not only those of its present one."""
        # Reads the choices off the caller's thread. The terminal's asks for a fresh list.
        self.read_models = read_models or partial(_model_refresh().kept_models, client)
        if client.viewer is not None:
            raise ValueError("Changing models requires the owner terminal")
        snapshot = client.send("snapshot")
        if "model_targets" not in snapshot:
            raise ValueError("Restart the run daemon to enable model selection")
        self.targets = [row for row in snapshot["model_targets"] if row["model"]]
        has_named_advisor = any(row["role"] == "advisor" for row in self.targets)
        self.names = {
            row["role"]: ("Advisor" if row["role"] == "side" and not has_named_advisor else agent_name(row["role"]))
            for row in self.targets
        }
        kinds = {"side_agent": "Side agent", "subagent": "Subagent", "worker": "Worker",
                 "swarm": "Swarm", "workflow": "Workflow"}
        for node in snapshot.get("nodes", []):
            if node["id"] in self.names and node["id"] not in _AGENT_NAMES:
                kind = json.loads(node["assignment"])[1]
                self.names[node["id"]] = f"{kinds.get(kind, '?')} · {node['id']}"
        if not self.targets:
            raise ValueError("No live agents with selectable models")
        self.state_dir = (
            Path(state_dir) if state_dir is not None
            else _side_agents_preference().default_preference_state_dir()
        )
        self.workspace = workspace
        self.client = client
        self.submit = submit
        self.target_index = self.index = 0
        self.step = PickerStep.AGENT
        self.catalog = None
        self.models = []
        self.requested = self.requested_effort = None
        self.selected_model = None
        self.details = {}
        self.across = across
        self.sign_in = ()
        self.bind_provider = False
        self.names["@children"] = "Subagents"
        parts = arguments.split()
        if len(parts) > 3:
            raise ValueError("Usage: /model [AGENT|side [MODEL [EFFORT]]]")
        if parts:
            names = {row["role"]: i for i, row in enumerate(self.targets)}
            role = names.get(parts[0])
            if role is None:
                aliases = {label.casefold(): key for key, label in self.names.items()}
                aliases.update(
                    {
                        "side": "side",
                        "side-agent": "side",
                        "side-agents": "side",
                        "all-side": "side",
                        "all_side_agents": "side",
                    }
                )
                if has_named_advisor:
                    aliases["advisor"] = "advisor"
                role = names.get(aliases.get(parts[0].casefold()))
            if role is None:
                raise ValueError(f"Unknown live agent {parts[0]}")
            self.target_index = role
            if len(parts) >= 2 and "/" in parts[1]:
                key, parts[1] = parts[1].split("/", 1)
                provider = subscriptions.ROUTE_BINDINGS.get(key)
                ids = self.target.get("supported_by_provider", {}).get(provider)
                if not ids or self.target["role"] == "side" or (self.target["role"] == "core" and not across):
                    raise ValueError("Use /providers for Core or the side group")
                if key != "synth" and not subscriptions.signed_in(key):
                    raise ValueError(f"Sign in with {format_provider_label(key)} first")
                if self.target["role"] != "core":
                    self.bind_provider = True
                    self.targets[role] = dict(self.target, provider=provider, supported_model_ids=ids)
                    if key != "synth":
                        self.target.setdefault("effort", None)
                elif provider != self.target["provider"]:
                    parts[1] = f"{key}/{parts[1]}"
            self.open_models(parts[1] if len(parts) >= 2 else None)
            self.requested = parts[1] if len(parts) >= 2 else None
            self.requested_effort = parts[2] if len(parts) == 3 else None

    @property
    def target(self):
        return self.targets[self.target_index]

    def open_models(self, typed: str | None = None):
        if self.across and self.target["role"] == "core":
            def read(provider):
                return self.read_models(provider, self.workspace, self.target.get("supported_model_ids"))

            self.catalog = self.submit(_account_models().accounts_models, self.client, read, self.target, typed)
        else:
            self.catalog = self.submit(
                self.read_models, self.target["provider"], self.workspace,
                self.target.get("supported_model_ids"),
            )
        self.step = PickerStep.MODEL
        self.models, self.sign_in = [], ()
        self.index = 0

    def refresh(self):
        if self.catalog is None or not self.catalog.done() or self.models or self.sign_in:
            return
        found = self.catalog.result()
        if isinstance(found, _account_models().AccountModels):
            found, self.sign_in = found.models, found.sign_in
        self.details = found
        self.models = list(self.details)
        if not self.models and not self.sign_in:
            raise ValueError("Provider returned no selectable models")
        current = self.target["model"]
        if current in self.models:
            self.index = self.models.index(current)

    def rows(self):
        if self.step is PickerStep.AGENT:
            title = "Choose an agent"
            names = [
                f"{self.names[row['role']]} · {row['model']}" for row in self.targets
            ]
            selected = self.target_index
        elif self.step is PickerStep.EFFORT:
            options = self.details[self.selected_model]
            title = f"{options.get('model', self.selected_model)} · Reasoning effort · {options['tier']}"
            names = options["efforts"]
            selected = self.index
        else:
            title = f"{self.names[self.target['role']]} · Choose a model"
            if not self.models:
                waiting = [("detail", "  " + line) for line in self.sign_in]
                return [("brand", title), *(waiting or [("muted", "Loading models…")])]
            if len(self.accounts()) == 1 and (source := self.details[self.models[0]].get("source")):
                title = f"{title} · {source}"
            names = [self.model_row(m) for m in self.models]
            selected = self.index
        start = max(0, selected - 5)
        rows = [("brand", f"{title}  {selected + 1}/{len(names)}")]
        heading = None
        for i in range(start, min(len(names), start + 6)):
            if self.step is PickerStep.MODEL and len(self.accounts()) > 1:
                account = self.details[self.models[i]].get("account")
                if account != heading:
                    heading = account
                    rows.append(("muted", account))
            rows.append(
                ("selection", "› " + names[i])
                if i == selected
                else ("detail", "  " + names[i])
            )
        if self.step is PickerStep.MODEL:
            rows += [("detail", "  " + line) for line in self.sign_in]
        if self.step is PickerStep.MODEL:
            from .core_eligibility import projected_core_refusal

            if refusal := projected_core_refusal(self.target):
                rows.append(("muted", f"{self.target['model']} · {refusal[1]}"))
        if self.step is PickerStep.MODEL and "privacy" in self.details[self.models[selected]]:
            rows += [("muted", "  " + line) for line in self.details[self.models[selected]]["privacy"]]
        return rows

    def accounts(self):
        """The accounts whose models are listed, in their order."""
        return list(dict.fromkeys(row.get("account") for row in self.details.values()))

    def refusal(self, model):
        """Why `model` cannot be used now, with the command that changes it."""
        details = self.details[model]
        if details.get("selectable", True):
            return None
        remedy = details.get("remedy")
        if remedy:
            from .model_list_view import Remedy

            fix = Remedy(remedy).command(details.get("provider", self.target["provider"]))
        else:
            fix = None
        return " · ".join(filter(None, (details["reason"], fix)))

    def model_row(self, model):
        details = self.details[model]
        parts = (details.get("label", model), self.refusal(model) or details.get("cost"))
        return " · ".join(filter(None, parts)) + ("  (current)" if model == self.target["model"] else "")

    def move(self, step):
        if self.step is PickerStep.AGENT:
            self.target_index = (self.target_index + step) % len(self.targets)
        elif self.step is PickerStep.EFFORT:
            self.index = (self.index + step) % len(
                self.details[self.selected_model]["efforts"]
            )
        elif self.models:
            self.index = (self.index + step) % len(self.models)

    def back(self):
        if self.step is PickerStep.AGENT:
            return False
        if self.step is PickerStep.EFFORT:
            self.index = self.models.index(self.selected_model)
            self.selected_model = None
            self.step = PickerStep.MODEL
        else:
            self.catalog = None
            self.step = PickerStep.AGENT
        self.requested = self.requested_effort = None
        return True

    def select(self):
        if self.step is PickerStep.AGENT:
            self.open_models()
        elif self.models:
            model = self.selected_model or self.requested or self.models[self.index]
            if model not in self.models:
                from .model_list_view import unknown_model

                raise ValueError(unknown_model(model, self.models))
            options = self.details[model]
            if (refusal := self.refusal(model)) is not None:
                raise ValueError(f"{model} · {refusal}")
            efforts = options.get("efforts", [])
            if self.requested_effort and self.requested_effort not in efforts:
                raise ValueError(
                    f"Unsupported effort for {model}: {self.requested_effort}"
                )
            if efforts and self.step is PickerStep.MODEL and not self.requested_effort:
                self.selected_model = model
                self.step = PickerStep.EFFORT
                self.requested = None
                current = (
                    self.target.get("effort") if model == self.target["model"] else None
                )
                default = current or options["default"]
                self.index = efforts.index(default) if default in efforts else 0
                return None
            effort = self.requested_effort or (efforts[self.index] if efforts else None)
            moves_to = options.get("provider")
            has_efforts = self.details.get(self.target["model"], {}).get("efforts")
            if effort and moves_to is None and "effort" not in self.target and has_efforts:
                raise ValueError("Restart the run daemon to enable effort selection")
            target_role = self.target["role"]
            target_provider = self.target["provider"]
            next_provider = moves_to if moves_to is not None else target_provider
            next_model = options["model"] if moves_to is not None else model
            if next_provider == "on-device":
                # The owner can disable inference while this picker is open.
                subscriptions.require_signed_in(next_provider)
            compacted: str | None = None

            def compact() -> None:
                nonlocal compacted
                compacted = slash.compact_before_model_switch(self.client)

            if moves_to is not None:
                if target_role != "core":
                    raise ValueError("provider_unavailable")
                model = options["model"]
                owner = self.client.send("owner_view")
                if owner["profile"]["core"] != target_provider:
                    raise ValueError("provider_changed")
                target_provider, _ = _account_models().move_core(
                    self.client, owner, moves_to, model, effort=effort, before_assign=compact,
                )
            elif target_role == "core" and next_model != self.target["model"]:
                compact()
            receipt = self.client.send(
                "set_model",
                role=target_role,
                provider=target_provider,
                model=model,
                effort=effort,
                **({"bind_provider": True} if self.bind_provider else {}),
            )
            sap = _side_agents_preference()
            if (not self.bind_provider and
                target_provider in sap.SIDE_MODEL_PROVIDERS
                and target_role in ("side", *sap.SIDE_AGENT_ROLES)
            ):
                sap.set_side_model_binding(
                    self.state_dir,
                    target_role,
                    target_provider,
                    model,
                    effort,
                )
            outcome = " · ".join(
                filter(
                    None,
                    (
                        self.names[self.target["role"]],
                        model,
                        effort,
                        options.get("tier"),
                        "Compacted" if compacted else None,
                    ),
                )
            )
            settings = SettingsOutcome.of(receipt)
            if settings is SettingsOutcome.QUEUED:
                outcome = f"{outcome} · {QUEUED_NOTE}"
            elif settings is SettingsOutcome.UNREPORTED:
                outcome = f"{outcome} · {UNREPORTED_NOTE}"
            return {"outcome": outcome, "result_seq": receipt.get("seq"), "settings": settings.value}

        return None


class ServiceTierPicker:
    def __init__(self, client, submit, arguments, workspace=None, *, role="core"):
        if client.viewer is not None:
            raise ValueError("Changing service tiers requires the owner terminal")
        snapshot = client.send("snapshot")
        parts = arguments.split()
        roles = {row["role"] for row in snapshot.get("model_targets", [])}
        if parts and parts[0].casefold() not in subscriptions.SERVICE_TIERS:
            proposed = parts.pop(0)
            role = proposed if proposed in roles else proposed.casefold()
            if role not in roles:
                raise ValueError(f"Unknown live agent {proposed}")
        self.requested = parts[0].casefold() if parts else ""
        if len(parts) > 1 or (self.requested and self.requested not in subscriptions.SERVICE_TIERS):
            raise ValueError("Usage: /service-tier [AGENT] [standard|fast|ultrafast]")
        self.target = next(
            (row for row in snapshot.get("model_targets", []) if row["role"] == role),
            None,
        )
        if not self.target or not self.target["model"]:
            raise ValueError("The active model has no selectable service tiers")
        if "service_tier" not in self.target:
            raise ValueError("Restart the run daemon to enable service tier selection")
        self.model = self.target["model"]
        self.client = client
        self.catalog = submit(
            partial(_model_refresh().kept_models, client), self.target["provider"], workspace,
            self.target.get("supported_model_ids"),
        )
        self.tiers = {}
        self.current = None
        self.index = 0

    def refresh(self):
        if self.tiers or not self.catalog.done():
            return
        details = self.catalog.result().get(self.model, {})
        if not details.get("selectable", True):
            raise ValueError("model_unavailable")
        self.tiers = details.get("service_tiers", {})
        if not self.tiers:
            raise ValueError(f"Service tiers unavailable for {self.model}")
        self.current = subscriptions.tier_label(self.target["service_tier"], details)
        if self.current in self.tiers:
            self.index = list(self.tiers).index(self.current)

    def rows(self):
        title = ("brand", f"{self.target['role']} · {self.model} · Service tier")
        if not self.tiers:
            return [title, ("muted", "Loading service tiers…")]
        rows = [title]
        for index, name in enumerate(self.tiers):
            active = index == self.index
            label = name.capitalize() + ("  (current)" if name == self.current else "")
            rows.append(
                (
                    "selection" if active else "detail",
                    ("› " if active else "  ") + label,
                )
            )
        return rows

    def move(self, step):
        if self.tiers:
            self.index = (self.index + step) % len(self.tiers)

    def back(self):
        return False

    def select(self):
        if not self.tiers:
            return None
        name = self.requested or list(self.tiers)[self.index]
        if name not in self.tiers:
            raise ValueError(f"{name.capitalize()} is unavailable for {self.model}")
        receipt = self.client.send(
            "set_service_tier",
            role=self.target["role"],
            provider=self.target["provider"],
            model=self.model,
            tier=self.tiers[name],
        )
        return {
            "outcome": f"{self.model} · {name.capitalize()}",
            "result_seq": receipt.get("seq"),
        }


def refresh_picker(picker, finish, status):
    """Update an open picker and record a selection when it settles."""
    if picker is None:
        return [], None, status
    try:
        picker.refresh()
        if picker.requested and (result := picker.select()):
            finish(result)
            # A queued change leaves the footer on the live model, so the status
            # line carries the pending change until something else replaces it.
            # The typed daemon outcome decides, never the display text. The value is a
            # string so the result stays JSON-safe in the stored command payload.
            queued = result.get("settings") == SettingsOutcome.QUEUED.value
            return [], None, result["outcome"] if queued else ""
        return picker.rows(), picker, status
    except (ValueError, KeyError, OSError) as error:
        status = why(error) or "Provider model list unavailable"
        finish({"outcome": status})
        return [], None, status
