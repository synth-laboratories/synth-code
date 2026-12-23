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
        "f539030742530c7f8d09d963786a904e5fd93d1bb41029df3c7fe9b2117d4cba",
    "mcp/guidance.py":
        "d6ee949bfed40826b3b3a7ef949e2ce4c051816f4b7d4ad18686e7c8bdf9270b",
    "mcp/schema.py":
        "c67465319363682a1019c3f9dbe6e501903eeb954146d60c56cf4ff701181919",
    "mcp/server.py":
        "d6e1e424be4a1898a3274e6fab78e239b009d9c279fe6410ca0af502c3b0a3b4",
    "packages/forge-lite/forge_lite.py":
        "92108d5a30c8a41443111ddece35cab615b04fe9ac2c8d186362986c70cb67cd",
    "packages/index-lite/index_answer.py":
        "321ed3b17b09ef279acc1595f8b8d874fd9ba917fc5fde91aa7f7efd8cfc9e93",
    "packages/index-lite/index_files.py":
        "046bc1a4bdc3b776283b5f4b214cbe007830fe2a74f9a465a51079e79de51d83",
    "packages/index-lite/index_limits.py":
        "833e42347493bc5a34fec8a8f35065bc406f1a3b05acd73a57ea963c74d8835f",
    "packages/index-lite/index_lite.py":
        "4804ff2aa99686661572485e55789de1d351ab99fd8a3a3adc514701f49fb412",
    "packages/index-lite/index_reader.py":
        "6080b0c7bb88f1934d60800f415305eda0be6974bb1cbaceb7dc3432af074ffc",
    "packages/index-lite/index_search.py":
        "0ef3438a4d677020d5f642dbfbb2d0a28f5d59c5b43e31056235831b00f0619f",
    "packages/index-lite/index_store.py":
        "a7538698c7f7596beb3e4bede62082df1d365a44e73a0e733a3ae06afbab9bd1",
    "packages/index-lite/index_text.py":
        "635ef2355516efcaf44840535717436f2401e13e35108235fcc19031859e1100",
    "packages/research-core/core.py":
        "68a14ebfa5a9248b1d738a11c310084407103326b35277c4884b7f300ee3b139",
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
