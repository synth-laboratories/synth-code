"""Which Ask answers go without an account: those that a model on this Mac writes.

Actor: the owner in a notebook. Operation: send words to one model. Resource: the words, and somebody else's
computer when the model is not here. Authority: a signed-in or connected account, as for every other model.
An agent session is another matter and never starts without an account (``core_accounts.require_account``).
"""

from __future__ import annotations

from pathlib import Path

from . import notebook_model_providers as model_providers
from . import notebook_provider_registry as registry
from .loopback_url import runs_at_ollama

__all__ = ("needs_account",)


def needs_account(owner: Path, provider: str, model: str) -> bool:
    """Whether the owner must be signed in before PROVIDER gets words.

    A provider that takes a key passes the words on, also when its address is on this Mac. Codex and Synth check
    their own sign-in.
    """
    if provider == model_providers.ProviderKind.LOCAL_LOOPBACK:
        return runs_at_ollama(model)
    if not model_providers.is_custom(owner, provider):
        return False
    try:
        profile = registry.get_provider(owner, provider)
    except registry.ProviderRegistryError:
        return True
    here = registry.is_loopback_url(profile.base_url) and profile.auth_pattern is registry.AuthPattern.NONE
    return not here or runs_at_ollama(model)
