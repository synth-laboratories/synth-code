"""The files of the Lite plugins and their SHA-256. Written by scripts/pin_lite_plugins.py."""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["PINS"]

PINS: Mapping[str, str] = {
    "adapters/glyph/projection.py":
        "ebc008a46749d9b70b95f8398a193c7f2f82aaebc8c2099f26260f514bbf892a",
    "adapters/model/model_step.py":
        "58e34069e1ecc604680e01c4d310fb64879db28f4719ab559e8ab2f2a42fe45a",
    "adapters/orchestra/controller.py":
        "6f1fc0927dd9a00dae83395de6aedbddee62bcbe526fee1799569ddb6856f9da",
    "adapters/orchestra/journal.py":
        "ef1c400a55d725587696a1b5ede7880f0177b0199ebae4a4105e7a0887e4264b",
    "adapters/orchestra/rollout.py":
        "464deecd25c69d66604fd2790324ba4730e52ce00298e0dfb33c4f2769ccec5a",
    "adapters/swift/projection.py":
        "1469dffcc7732ccc41b253fae5ebb214ed86da244fcc13823dcf2a88ea58f1ec",
    "adapters/temper/projection.py":
        "885278b1f3e47b69afcb4eedbe5b65670ff897cc4d68ed3c07f6baa81d77271b",
    "cli/synth-research":
        "040b440ae23f4ec30514c54f7aa7a8c097b96a0c05edcddd0ae4da68a640a401",
    "mcp/guidance.py":
        "19ac7edbbb5668e0a39a59a99b5edc4a57bdf511c5251645eab6b739768c364b",
    "mcp/schema.py":
        "e4f5e03b629ba56f93f87180dd18065c895a5c746c6ab6e5a18474ac28c3f59d",
    "mcp/server.py":
        "3003d89ee1f3c77b6effba7310b3ecebfc8e3cc771f9fc7345536b0dd5e07567",
    "packages/forge-lite/forge_lite.py":
        "92108d5a30c8a41443111ddece35cab615b04fe9ac2c8d186362986c70cb67cd",
    "packages/index-lite/index_answer.py":
        "df35ef6f990c181e053246179f5f2320b71d33cae71cd6fc60a461946f481cd3",
    "packages/index-lite/index_files.py":
        "046bc1a4bdc3b776283b5f4b214cbe007830fe2a74f9a465a51079e79de51d83",
    "packages/index-lite/index_labels.py":
        "891b0a7915ef55b740631bca3746fbc357385aca599e0017fde920f2c2f78279",
    "packages/index-lite/index_limits.py":
        "7f263cadffc9d59fd9ff85d4502609bf20f72e8bd0cea12ef96c2d8bbaaeacb8",
    "packages/index-lite/index_lite.py":
        "64dba3165845a906418906882dbe45fae3d2f26ebebae10fe160a84b35850034",
    "packages/index-lite/index_reader.py":
        "0b724108f9815177892f8f235bec3b338eca752313b0fcc97b9e41fa94fdb8fb",
    "packages/index-lite/index_search.py":
        "2fce8c1775ef5a2bb95c5da256bf9a759e73b66387bbba66a44dd39990047e25",
    "packages/index-lite/index_store.py":
        "ba38f816262351d6077b1cb179d9275b356e399337eb3207c605015cc963ad91",
    "packages/index-lite/index_text.py":
        "63905e11950101da426c94f005a7a688c50b172182fc0b5e56a972e77e242bb6",
    "packages/research-core/core.py":
        "212df9fb1cc74aa4babf1bc58f8a2e5c4eb728144b60e20a216c9cf81f85d985",
    "packages/rhodes-lite/rhodes_lite.py":
        "764ec2f2e4069f4b3f2b7d6f12ab40dbef46eddc772f3c8bd1c5b5acaf58bd0c",
    "packages/rhodes-lite/trial_spec.py":
        "8c112da2b99d47cc77d7e7c62532d05d54484bead28783d4ccb25ec2120ac215",
    "plugins/forge-lite/plugin.json":
        "d38f8949f83e0696a2ae51ec0625f676166f1617d20fbe7a2452a8aa1c2933d0",
    "plugins/index-lite/plugin.json":
        "4ed223d1cf50f1d065784425fbd8e8f18d743c833d056fb17c48b18d8f0c2dbd",
    "plugins/rhodes-lite/plugin.json":
        "b14993f83a36a76f46fe3fca54f6a1fee2364c60de9a256509d913fb207896e4",
}
