"""SHA-256 of every file the Lite plugins had while their command was `synth`.

Their own `install.py` copied these from one of 8 revisions. It wrote the first line of
`cli/synth` itself, so that digest covers the rest of the file.
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["EARLIER_PINS"]

EARLIER_PINS: Mapping[str, frozenset[str]] = {
    "adapters/glyph/projection.py": frozenset({
        "ebc008a46749d9b70b95f8398a193c7f2f82aaebc8c2099f26260f514bbf892a",
    }),
    "adapters/model/model_step.py": frozenset({
        "6023e27bead50f66229fab168f1407758b85f019880fc22e7cf76bbdd4e9e4e5",
    }),
    "adapters/orchestra/controller.py": frozenset({
        "79e0b05e7ae51b1c30455528fae0cd7216216f15a776f4d17227f5c1b8c7c617",
    }),
    "adapters/orchestra/journal.py": frozenset({
        "c012dcd94f13518121f9e460197457a2af95039eef2db8c68f78326fd640fc74",
    }),
    "adapters/orchestra/rollout.py": frozenset({
        "8c39148dec73d0b39cc545d2872be55137d53134bec46a80e5393717160467ec",
        "cae234be8b77b7922f6eb5273684e57421357566b6bc8511919493c1067d22ce",
    }),
    "adapters/swift/projection.py": frozenset({
        "1469dffcc7732ccc41b253fae5ebb214ed86da244fcc13823dcf2a88ea58f1ec",
    }),
    "adapters/temper/projection.py": frozenset({
        "885278b1f3e47b69afcb4eedbe5b65670ff897cc4d68ed3c07f6baa81d77271b",
    }),
    "cli/synth": frozenset({
        "ccb91d557b5e7b45a9c30ac653710b743321a99a0e5c50b48ad47e4a929f158f",
        "e2b83005fe395dd0af7959a0ff22462c6a034fb7d229f299033c110f20cea8e6",
    }),
    "mcp/guidance.py": frozenset({
        "76fc9db4a270d16b2e52edc1286de0c2590e53fc9096debf0e59cf6c41e0c08c",
    }),
    "mcp/schema.py": frozenset({
        "97e4d6cfcd425a0a4dc258206f25012668fa13e06fd86744d83c1933021a1e3c",
        "c2ea4f47d538fbdefca1cc50881b84e01ad7f1bc8d3b43b048b6ec14881f169e",
        "f9a5bc348143a6d5223b5915a3e44a93e55da38c4ef4c3252ae9fb310b22d2f8",
    }),
    "mcp/server.py": frozenset({
        "23668b94fa47257415029d4f55d8a821c1be60cd35b8e9b85aca75329bda6956",
        "80de0882ced618ca667f9a1131f26ece0e97b54c9a7df23f661fdc180fdd3258",
        "b3ffb4cd3877af62ecbade875e8a5a396aed69ab4d0e4e4ec781413dc2b79a21",
    }),
    "packages/forge-lite/forge_lite.py": frozenset({
        "dd9c53404b5c9e0df310d4407e5b15e85d4bacc36779d253070dea2ef4089f05",
    }),
    "packages/index-lite/index_answer.py": frozenset({
        "321ed3b17b09ef279acc1595f8b8d874fd9ba917fc5fde91aa7f7efd8cfc9e93",
        "71b2bba8e6eafb68dc8c57ab47da28003e8ee739349afbd206afce74ee0d83e1",
    }),
    "packages/index-lite/index_files.py": frozenset({
        "046bc1a4bdc3b776283b5f4b214cbe007830fe2a74f9a465a51079e79de51d83",
        "d00d79bb7f9cc19cbc87f74b13e523ea552da6d141bf453d2baf7deeada5f9d4",
    }),
    "packages/index-lite/index_limits.py": frozenset({
        "06c2e3ca046fcce2043925925315f74a3b13cd71fdfea7cd9684e708cfbe5216",
        "538db33e04439d18e933b95c5645aa9ec3eb1370cbf12740b907faffec7340aa",
        "833e42347493bc5a34fec8a8f35065bc406f1a3b05acd73a57ea963c74d8835f",
    }),
    "packages/index-lite/index_lite.py": frozenset({
        "4bb5b18156e3435439ed4d6ad1b7e574dfc2fb3968b48ec624b49c16112e59e3",
        "849bfa31f3af4140f5f779d062e39a4138379d3cf7718510ab6cd296f96aba1d",
        "9961390c43b4c58e3709001cdeaded305cc1cd1da422454739b76527e6e886aa",
        "b7b66f9ed59181f7a622ba9d8605458acfd21dc444722c61d61e3006bfca03ef",
        "bb089a7de7c1d11d811c4201368c40c4abf19018f7688f1b38e2140f7251d3cb",
    }),
    "packages/index-lite/index_reader.py": frozenset({
        "12c5f060eb228bfc485f92774e76b6e2b4432bcf6b2137d114e6da06478d2836",
        "6080b0c7bb88f1934d60800f415305eda0be6974bb1cbaceb7dc3432af074ffc",
        "6bac2af2784307a233f3e13dd4bb2b5dd123f6a14552d2ab2eaf71578a94d73d",
    }),
    "packages/index-lite/index_search.py": frozenset({
        "0ef3438a4d677020d5f642dbfbb2d0a28f5d59c5b43e31056235831b00f0619f",
        "1d22637a1f9d227f693b73bcdb6f0c5ab8f07b44ee898218959520e2bb583918",
        "8492a1f97fd6924535a7330fad557b50c28f2f5dc16f4aa22ee06c0e46217bf4",
    }),
    "packages/index-lite/index_store.py": frozenset({
        "03291289bfb6b204f58b467ff7c0de2d6ecd4ad238d80357e8668c4515f93316",
        "257ea5f50e6d2819204d8ca35fea1b20b9b8eda579a6a0ff66c76571dd932668",
    }),
    "packages/index-lite/index_text.py": frozenset({
        "3d42d0ddcec2ffaf8eccae8a0ecbd6891f20233990041ad2c10ed1f57394148c",
        "ff1d63c8a9424e26f93ef65041550a3546fd38438c28ad6adbb5d919767cede1",
    }),
    "packages/research-core/core.py": frozenset({
        "27b6230636a212f1f71bd6f7ce96e05fa9dfaf93bb63f921c52914403d480191",
        "6d3b140e3323fba01c80361ce5ff4a8b355be6ca1890ee12e86f2a84b827af0d",
    }),
    "packages/rhodes-lite/rhodes_lite.py": frozenset({
        "b5b1a45272cbf0324cdf4484c1b7de3322bca159bd96a3b96fa539a98f891e21",
        "d15355ea902f1d89fb4e26c72881287d8fe57fb22bf99eeb2b04f812088a65f2",
    }),
    "plugins/forge-lite/plugin.json": frozenset({
        "6310ecbc4c727be0d61b271921dd3102bd5b871e45296c9743585ebdc6f46ad8",
    }),
    "plugins/index-lite/plugin.json": frozenset({
        "b5dadc6bcc1c166252c72e09d817e3b629ef24f6757e16c3af28ab473eb1ecb7",
        "e525a6a62d10c24bfbd27b4170bab0fea08865fa066c4e104653d12aed572b7c",
    }),
    "plugins/rhodes-lite/plugin.json": frozenset({
        "00fb5f11bbe990dd99537bd4e9c5c3a42025db76c983be7ae82e2d489215d67e",
    }),
}
