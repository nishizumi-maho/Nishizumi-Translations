"""Catalog of everything the app can install for the user.

This module is pure data plus a little platform logic. The download and install
mechanics live in :mod:`jp2subs.runtime.manager`.

Every download is pinned: an exact revision, an exact size and a SHA-256. A
repository that changes, or a mirror that serves something else, makes the
install fail instead of quietly giving people a different file.
"""
from __future__ import annotations

import platform
import shutil
import sys
from dataclasses import dataclass
from enum import StrEnum


class ComponentKind(StrEnum):
    MODEL = "model"
    TRANSLATION = "translation"
    ENGINE = "engine"
    TOOL = "tool"
    ACCELERATION = "acceleration"


#: File formats, which decide the engine that runs a model.
GGML = "ggml"
CT2 = "ct2"
GGUF = "gguf"


@dataclass(frozen=True)
class RemoteFile:
    """One file to download, and proof of what it has to be."""

    name: str
    url: str
    size: int = 0
    sha256: str = ""
    #: Unpacked after download instead of being kept.
    is_archive: bool = False
    #: Of an archive, the file names worth keeping. Empty keeps everything.
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class Component:
    """One installable item shown in the app's Components page."""

    key: str
    name: str
    kind: ComponentKind
    summary: str
    #: Approximate download size in bytes. Taken from ``files`` when those are pinned.
    approx_size: int = 0
    #: Hugging Face repository the files come from, and the exact commit.
    repo_id: str = ""
    revision: str = ""
    files: tuple[RemoteFile, ...] = ()
    #: ``ggml``, ``ct2`` or ``gguf``.
    engine: str = ""
    #: PyPI distributions bundled into an acceleration pack.
    wheels: tuple[tuple[str, str], ...] = ()
    #: Name used in the settings file and on the command line.
    model_alias: str = ""
    quality: str = ""
    speed: str = ""
    recommended: bool = False
    required: bool = False
    notes: str = ""
    license: str = ""
    #: whisper.cpp preset for timing tokens from the attention maps.
    dtw: str = ""
    #: The model must be fed one phrase at a time.
    clip_only: bool = False
    #: Video memory a translation model wants to run entirely on the card.
    memory: int = 0
    #: Lines a translation model handles well in one request.
    batch: int = 1
    #: No longer offered, but a copy already on disk keeps working.
    retired: bool = False
    #: Set for models added by the user rather than shipped in the catalog.
    custom: bool = False

    @property
    def size(self) -> int:
        """Bytes to download, exact when the files are pinned."""

        return sum(item.size for item in self.files) or self.approx_size

    @property
    def place(self) -> str:
        """The folder it goes into, below the data folder."""

        if self.kind is ComponentKind.MODEL:
            if self.engine == GGML:
                return f"models/ggml/{self.model_alias.split(':', 1)[-1]}"
            return f"models/{self.model_alias or custom_slug(self.repo_id)}"
        if self.kind is ComponentKind.TRANSLATION:
            return f"models/translation/{self.key.split(':', 1)[-1]}"
        return {ComponentKind.ENGINE: "tools/engine", ComponentKind.ACCELERATION: "tools/cuda"}.get(
            self.kind, f"tools/{self.key.split(':', 1)[-1]}"
        )

    @property
    def engine_label(self) -> str:
        return {GGML: "any graphics card or CPU", CT2: "NVIDIA or CPU"}.get(self.engine, "")


GB = 1024**3
MB = 1024**2


def _hf(repo: str, revision: str, *files: tuple[str, int, str]) -> tuple[RemoteFile, ...]:
    return tuple(
        RemoteFile(name, f"https://huggingface.co/{repo}/resolve/{revision}/{name}", size, sha)
        for name, size, sha in files
    )


# --- speech models: ggml, for whisper.cpp ----------------------------------

_WHISPER_CPP = "ggerganov/whisper.cpp"
_WHISPER_CPP_REVISION = "5359861c739e955e79d9a303bcbc70fb988958b1"


def _ggml(alias: str, file: tuple[str, int, str], *, repo: str = "", revision: str = "", **fields) -> Component:
    repo, revision = repo or _WHISPER_CPP, revision or _WHISPER_CPP_REVISION
    return Component(
        key=f"ggml:{alias}",
        model_alias=f"ggml:{alias}",
        kind=ComponentKind.MODEL,
        engine=GGML,
        repo_id=repo,
        revision=revision,
        files=_hf(repo, revision, file),
        **fields,
    )


def _ct2(alias: str, repo: str, revision: str, *files: tuple[str, int, str], **fields) -> Component:
    return Component(
        key=f"model:{alias}",
        model_alias=alias,
        kind=ComponentKind.MODEL,
        engine=CT2,
        repo_id=repo,
        revision=revision,
        files=_hf(repo, revision, *files),
        **fields,
    )


_TURBO = {
    "name": "Whisper Large v3 Turbo",
    "summary": "Best all-round choice. The fewest missed lines on long Japanese recordings in our tests.",
    "quality": "Excellent",
    "speed": "Fast",
    "recommended": True,
    "license": "MIT",
}
_LARGE = {
    "name": "Whisper Large v3",
    "summary": "The full-size model. Slower, and steadier on emotional speech; try it where Turbo repeats itself.",
    "quality": "Excellent",
    "speed": "Slow",
    "license": "MIT",
}
_SMALL = {
    "name": "Whisper Small",
    "summary": "A quick draft on a weak computer. Expect more mistakes.",
    "quality": "Basic",
    "speed": "Very fast",
    "license": "MIT",
}
_ANIME = {
    "name": "Anime Whisper",
    "summary": "Trained on acted lines from games. For anime and drama, including cries and whispers.",
    "quality": "Very good (acted speech)",
    "speed": "Fast",
    "clip_only": True,
    "license": "MIT",
    "notes": "Works phrase by phrase, so timing follows the pauses in the audio instead of single words.",
}

_PREPROCESSOR = (
    "preprocessor_config.json",
    340,
    "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711",
)
_VOCABULARY_V3 = (
    "vocabulary.json",
    1068114,
    "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1",
)

_GGML_MODELS: tuple[Component, ...] = (
    _ggml(
        "large-v3-turbo",
        (
            "ggml-large-v3-turbo-q5_0.bin",
            574041195,
            "394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2",
        ),
        dtw="large.v3.turbo",
        **_TURBO,
    ),
    _ggml(
        "large-v3",
        (
            "ggml-large-v3-q5_0.bin",
            1081140203,
            "d75795ecff3f83b5faa89d1900604ad8c780abd5739fae406de19f23ecd98ad1",
        ),
        dtw="large.v3",
        **_LARGE,
    ),
    _ggml(
        "small",
        (
            "ggml-small-q8_0.bin",
            264464607,
            "49c8fb02b65e6049d5fa6c04f81f53b867b5ec9540406812c643f177317f779f",
        ),
        dtw="small",
        **_SMALL,
    ),
    _ggml(
        "anime-whisper",
        (
            "ggml-anime-whisper-q5_0.bin",
            537819875,
            "d5b6111bc84107bc641413516a9af083820014ea175ae3a42be05499b86d155c",
        ),
        repo="Aratako/anime-whisper-ggml",
        revision="35b467f144c62a3ab2d84bfbb517d6af5135444a",
        **_ANIME,
    ),
)

# --- speech models: CTranslate2, for faster-whisper ------------------------

_CT2_MODELS: tuple[Component, ...] = (
    _ct2(
        "large-v3-turbo",
        "dropbox-dash/faster-whisper-large-v3-turbo",
        "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
        ("config.json", 2263, "b0253ea6c0d3bea6b1e19e91a02acfd3b53f4467362efcb5a3e6b16c9b3a9b7e"),
        ("model.bin", 1617884929, "e76620f83d5f5b69efd3d87e3dc180c1bd21df9fbebacfd4335e5e1efcc018da"),
        _PREPROCESSOR,
        ("tokenizer.json", 2710337, "297b13372ac43916285644fb9687add3cc62ee2a1adb60da3dc25cc94c1871fd"),
        _VOCABULARY_V3,
        **_TURBO,
    ),
    _ct2(
        "large-v3",
        "Systran/faster-whisper-large-v3",
        "edaa852ec7e145841d8ffdb056a99866b5f0a478",
        ("config.json", 2394, "a9306624f5ec14270a014b647e5c316b6e03a662c369758d1b90697a7b0655b9"),
        ("model.bin", 3087284237, "69f74147e3334731bc3a76048724833325d2ec74642fb52620eda87352e3d4f1"),
        _PREPROCESSOR,
        ("tokenizer.json", 2480617, "6d8cbd7cd0d8d5815e478dac67b85a26bbe77c1f5e0c6d76d1ce2abc0e5f21ca"),
        _VOCABULARY_V3,
        **_LARGE,
    ),
    _ct2(
        "small",
        "Systran/faster-whisper-small",
        "536b0662742c02347bc0e980a01041f333bce120",
        ("config.json", 2370, "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828"),
        ("model.bin", 483546902, "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671"),
        ("tokenizer.json", 2203239, "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab"),
        ("vocabulary.txt", 459861, "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913"),
        **_SMALL,
    ),
    _ct2(
        "ja-760m",
        "efwkjn/faster-whisper-ja-760M",
        "341201ba3e542985d2ad3f78dafb9c1665535013",
        ("config.json", 1939, "bcfb2a088f877249947d7862ede28c5a687e9ebfefaab0db50b1f718a1085139"),
        ("model.bin", 1511322369, "46ac4b1f0416a6637c84648d86fc0872d40a1f64fae87bfbb7eb1c176e4fabd2"),
        _PREPROCESSOR,
        ("tokenizer.json", 614662, "a6e3c4b9b38522e520a430bd671328bf76f25724eaccf9489995465673c35007"),
        ("vocabulary.json", 176885, "e19f6c43f9821144914f7b15816187eb86f915123a7582048bdc146a739dc3d7"),
        name="Whisper Japanese 760M",
        summary="Turbo-sized model retrained on Japanese. Much better than Turbo on visual novels, anime and games.",
        quality="Excellent (acted speech)",
        speed="Fast",
        license="Apache-2.0",
        notes="Japanese only. On long unscripted recordings such as talks, Turbo makes fewer mistakes.",
    ),
    _ct2(
        "anime-whisper",
        "quantumcookie/anime-whisper-ct2-fp16",
        "8ad0b0053dd0af6e108eea290e6f50a3aea49008",
        ("config.json", 2394, "a9306624f5ec14270a014b647e5c316b6e03a662c369758d1b90697a7b0655b9"),
        ("model.bin", 1512927867, "3a20db4ea35c80e0e4302565560de93af7191b24c9e4dcfa67411ce33bc67d7e"),
        _PREPROCESSOR,
        ("tokenizer.json", 2481381, "f70c9740a90657b489cf05b0fa0605c1d497db542f11a70a8cc80a025c94c7d8"),
        _VOCABULARY_V3,
        **_ANIME,
    ),
)


def _retired(alias: str, name: str, repo: str, size: int, reason: str) -> Component:
    return Component(
        key=f"model:{alias}",
        model_alias=alias,
        kind=ComponentKind.MODEL,
        engine=CT2,
        repo_id=repo,
        name=name,
        summary=reason,
        approx_size=size,
        retired=True,
    )


#: Offered by earlier versions. Copies already downloaded keep working and can
#: be removed; new installs get something better from the lists above.
_RETIRED_MODELS: tuple[Component, ...] = (
    _retired("tiny", "Whisper Tiny", "Systran/faster-whisper-tiny", 75 * MB,
             "Replaced: too many mistakes in Japanese to be useful."),
    _retired("base", "Whisper Base", "Systran/faster-whisper-base", 141 * MB,
             "Replaced: too many mistakes in Japanese to be useful."),
    _retired("medium", "Whisper Medium", "Systran/faster-whisper-medium", 1450 * MB,
             "Replaced: Large v3 Turbo is the same size, faster and more accurate."),
    _retired("distil-large-v3", "Distil Whisper Large v3", "Systran/faster-distil-whisper-large-v3", 1450 * MB,
             "Replaced: it was made for English."),
    _retired("large-v2", "Whisper Large v2", "Systran/faster-whisper-large-v2", 2950 * MB,
             "Replaced by Large v3."),
    _retired("kotoba-v2", "Kotoba Whisper v2.0", "kotoba-tech/kotoba-whisper-v2.0-faster", 1450 * MB,
             "Replaced: on long recordings it left out about a quarter of the lines in our tests."),
    _retired("kotoba-bilingual", "Kotoba Whisper Bilingual v1.0", "kotoba-tech/kotoba-whisper-bilingual-v1.0-faster",
             1450 * MB, "Replaced: it leaves out lines on long recordings."),
    _retired("large-v2-ja", "Whisper Large v2 (Japanese tuned)", "zh-plus/faster-whisper-large-v2-japanese-5k-steps",
             2950 * MB, "Replaced by Whisper Japanese 760M."),
)  # fmt: skip

# --- translation -----------------------------------------------------------
# Hy-MT3 is Apache-2.0 and covers every language the app lists. It runs on the
# same engine as the speech models, on any graphics card or on the CPU.

_HY_MT3 = "Tencent Hy-MT3. "

_TRANSLATION_MODELS: tuple[Component, ...] = (
    Component(
        key="translate:hy-mt3-7b",
        name="AI translator (7B)",
        kind=ComponentKind.TRANSLATION,
        engine=GGUF,
        summary="Translates on your own computer with the surrounding dialogue in view. No account, nothing sent anywhere.",
        repo_id="tencent/Hy-MT3-7B-GGUF",
        revision="4447cb3fa166b0a9b7219fe942a7fa979ac46423",
        files=_hf(
            "tencent/Hy-MT3-7B-GGUF",
            "4447cb3fa166b0a9b7219fe942a7fa979ac46423",
            (
                "Hy-MT3-7B-Q4_K_M.gguf",
                5145531232,
                "e08a5098918c6615e1a84fbe714637237bfdc832e17761bdde4bb65878eb17c9",
            ),
        ),
        quality="Very good",
        speed="Fast on a graphics card",
        recommended=True,
        license="Apache-2.0",
        memory=7 * GB,
        batch=12,
        notes=_HY_MT3 + "Wants a graphics card with 8 GB of memory; it also runs on the CPU, slowly.",
    ),
    Component(
        key="translate:hy-mt3-1.8b",
        name="AI translator, light (1.8B)",
        kind=ComponentKind.TRANSLATION,
        engine=GGUF,
        summary="The small version, for computers without a strong graphics card.",
        repo_id="tencent/Hy-MT3-1.8B-GGUF",
        revision="02969629feae5b30a9c084179517a5de188f8862",
        files=_hf(
            "tencent/Hy-MT3-1.8B-GGUF",
            "02969629feae5b30a9c084179517a5de188f8862",
            (
                "Hy-MT3-1.8B-Q8_0.gguf",
                1908528448,
                "03e246991a57d31fe01ac203331e032eabd327ffd0098e570411b811f6119af8",
            ),
        ),
        quality="Good",
        speed="Fast",
        license="Apache-2.0",
        memory=3 * GB,
        notes=_HY_MT3 + "Weaker in Greek, Romanian, Hungarian and the Nordic languages.",
    ),
    Component(
        key="translate:nllb-200-600m",
        name="NLLB-200 offline translator",
        kind=ComponentKind.TRANSLATION,
        engine=CT2,
        summary="The translator of earlier versions. It sees one line at a time and its licence forbids commercial use.",
        approx_size=1200 * MB,
        repo_id="JustFrederik/nllb-200-distilled-600M-ct2-float16",
        license="CC-BY-NC-4.0 (non-commercial)",
        retired=True,
    ),
)

# --- the engine ------------------------------------------------------------

#: whisper.cpp 1.9.6 and llama.cpp 1.2.0, published under their build tags.
_WHISPER_BUILD = "b5907"
_LLAMA_BUILD = "b13368"

#: whisper-cli finds its backends next to itself, and so does llama-server. The
#: ggml libraries always come as one set from the llama.cpp archive, which is
#: the official build that includes Vulkan; whisper.cpp's own archive does not.
_WHISPER_MEMBERS = ("whisper-cli.exe", "whisper-vad-speech-segments.exe", "whisper.dll")
_LLAMA_MEMBERS = (
    "llama-server.exe",
    "llama-server-impl.dll",
    "llama-common.dll",
    "llama.dll",
    "mtmd.dll",
    "libomp.dll",
    "ggml*.dll",
    "LICENSE*",
)

_ENGINE_WINDOWS = Component(
    key="engine:ggml",
    name="Graphics card engine",
    kind=ComponentKind.ENGINE,
    summary="Runs speech recognition and the AI translator on AMD, NVIDIA and Intel cards, or on the CPU.",
    files=(
        RemoteFile(
            "whisper-bin-x64.zip",
            f"https://github.com/ggml-org/whisper.cpp/releases/download/{_WHISPER_BUILD}/whisper-bin-x64.zip",
            9168428,
            "ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b",
            members=_WHISPER_MEMBERS,
            is_archive=True,
        ),
        RemoteFile(
            f"llama-{_LLAMA_BUILD}-bin-win-vulkan-x64.zip",
            "https://github.com/ggml-org/llama.cpp/releases/download/"
            f"{_LLAMA_BUILD}/llama-{_LLAMA_BUILD}-bin-win-vulkan-x64.zip",
            30696248,
            "77549767d85ad0fa04d8c5823394baad7b24ee032e2f444b065c65d51e125a07",
            members=_LLAMA_MEMBERS,
            is_archive=True,
        ),
        *_hf(
            "ggml-org/whisper-vad",
            "9ffd54a1e1ee413ddf265af9913beaf518d1639b",
            (
                "ggml-silero-v6.2.0.bin",
                885098,
                "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987",
            ),
        ),
    ),
    recommended=True,
    revision=f"{_WHISPER_BUILD}+{_LLAMA_BUILD}",
    license="MIT",
    notes="Official whisper.cpp 1.9.6 and llama.cpp 1.2.0 builds, using Vulkan. Needs only a normal graphics driver.",
)

# --- ffmpeg ----------------------------------------------------------------
# The month-end builds are kept for two years. The shared variant does the same
# job as the static one at less than half the download.

_FFMPEG_SUMMARY = "Extracts audio, muxes and burns subtitles. The app cannot run without it."
_FFMPEG_BUILD = "https://github.com/BtbN/FFmpeg-Builds/releases/download/autobuild-2026-11-30-12-45/"


def _ffmpeg(size: int, *files: RemoteFile, notes: str = "") -> Component:
    return Component(
        key="tool:ffmpeg",
        name="FFmpeg",
        kind=ComponentKind.TOOL,
        summary=_FFMPEG_SUMMARY,
        approx_size=size,
        files=files,
        required=True,
        recommended=True,
        license="GPL-3.0",
        notes=notes,
    )


_FFMPEG_WINDOWS = _ffmpeg(
    0,
    RemoteFile(
        "ffmpeg-n8.1-win64.zip",
        _FFMPEG_BUILD + "ffmpeg-n8.1.3-1018-g945159fc5b-win64-gpl-shared-8.1.zip",
        90965317,
        "c857d67074b27ebbe31f22aaffea840dbf471d199c141b7fa89f1f18c28c4022",
        is_archive=True,
    ),
)
_FFMPEG_LINUX = _ffmpeg(
    0,
    RemoteFile(
        "ffmpeg-n8.1-linux64.tar.xz",
        _FFMPEG_BUILD + "ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-8.1.tar.xz",
        62407624,
        "3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da",
        is_archive=True,
    ),
)
_FFMPEG_MACOS = _ffmpeg(
    40 * MB,
    RemoteFile("ffmpeg.zip", "https://evermeet.cx/ffmpeg/getrelease/ffmpeg/zip", is_archive=True),
    RemoteFile("ffprobe.zip", "https://evermeet.cx/ffmpeg/getrelease/ffprobe/zip", is_archive=True),
    notes="Built for Intel Macs. On Apple silicon, 'brew install ffmpeg' gives a native copy the app will find.",
)

#: Where to look once a pinned build is no longer available. These names point
#: at the newest build of the same release branch.
FFMPEG_FALLBACK = {
    "win": ("BtbN/FFmpeg-Builds", "latest", "ffmpeg-n8.1-latest-win64-gpl-shared-8.1.zip"),
    "linux": ("BtbN/FFmpeg-Builds", "latest", "ffmpeg-n8.1-latest-linux64-gpl-8.1.tar.xz"),
}

# --- NVIDIA libraries for faster-whisper -----------------------------------

_CUDA_PACK = Component(
    key="accel:cuda",
    name="CUDA libraries for faster-whisper",
    kind=ComponentKind.ACCELERATION,
    summary="Lets the faster-whisper models run on an NVIDIA card. The graphics card engine above does not need this.",
    files=(
        RemoteFile(
            "nvidia_cublas_cu12-12.8.5.5-py3-none-win_amd64.whl",
            "",  # resolved through PyPI, see ``wheels``
            567543364,
            "1e272895b82946b4db6f592d9080291fb60f78c9fe253a5c71ba5ebb74864c3e",
            is_archive=True,
        ),
    ),
    wheels=(("nvidia-cublas-cu12", "12.8.5.5"),),
    license="NVIDIA proprietary",
    notes="Only useful with an NVIDIA card and a recent driver.",
)


# --- lookups ---------------------------------------------------------------


def is_windows() -> bool:
    return sys.platform.startswith("win")


def is_x64() -> bool:
    return platform.machine().lower() in {"amd64", "x86_64", "x64"}


def ffmpeg_component() -> Component:
    if is_windows():
        return _FFMPEG_WINDOWS
    if sys.platform == "darwin":
        return _FFMPEG_MACOS
    return _FFMPEG_LINUX


def engine_component() -> Component | None:
    """The whisper.cpp/llama.cpp engine, where official builds of it exist."""

    return _ENGINE_WINDOWS if is_windows() and is_x64() else None


def can_run(engine: str) -> bool:
    """Whether models of a format can run here: with our engine, or with a program the user installed."""

    program = {GGML: "whisper-cli", GGUF: "llama-server"}.get(engine)
    return program is None or engine_component() is not None or shutil.which(program) is not None


def cuda_component() -> Component | None:
    """The CUDA libraries, when the current platform can actually use them."""

    return _CUDA_PACK if is_windows() and is_x64() else None


def models(engine: str | None = None) -> tuple[Component, ...]:
    """Speech models on offer, ordered the way the UI should list them."""

    offered = _GGML_MODELS + _CT2_MODELS
    return tuple(item for item in offered if engine in (None, item.engine))


def retired_models() -> tuple[Component, ...]:
    return _RETIRED_MODELS


def translation_models(*, include_retired: bool = False) -> tuple[Component, ...]:
    return tuple(item for item in _TRANSLATION_MODELS if include_retired or not item.retired)


def custom_model(
    repo_id: str,
    *,
    approx_size: int = 0,
    name: str = "",
    revision: str = "",
    files: tuple[RemoteFile, ...] = (),
    engine: str = CT2,
) -> Component:
    """Build a catalog entry for a repository the user found through search."""

    prefix = "ggml:" if engine == GGML else ""
    return Component(
        key=f"{prefix or 'model:'}hf:{repo_id}",
        name=name or repo_id.split("/")[-1],
        kind=ComponentKind.MODEL,
        summary=f"Downloaded from Hugging Face: {repo_id}",
        approx_size=approx_size,
        repo_id=repo_id,
        revision=revision,
        files=files,
        engine=engine,
        model_alias=prefix + custom_slug(repo_id),
        custom=True,
    )


def custom_slug(repo_id: str) -> str:
    """Folder-safe identifier for a Hugging Face repository.

    The owner separator becomes a double underscore so ``owner/name`` cannot
    collide with a repository actually called ``owner_name``.
    """

    marked = repo_id.strip().replace("/", "__")
    cleaned = "".join(char if char.isalnum() or char in {"-", "_", "."} else "_" for char in marked)
    return cleaned.strip("._") or "custom-model"


def all_components() -> tuple[Component, ...]:
    """What the app offers on this computer."""

    return tuple(item for item in everything() if can_run(item.engine) and not item.retired)


def everything() -> tuple[Component, ...]:
    """What the app offers or used to offer, on any computer."""

    items: list[Component] = [ffmpeg_component()]
    for extra in (engine_component(),):
        if extra:
            items.append(extra)
    items += [*models(), *_RETIRED_MODELS, *_TRANSLATION_MODELS]
    cuda = cuda_component()
    if cuda:
        items.append(cuda)
    return tuple(items)


def component(key: str) -> Component | None:
    return next((item for item in everything() if item.key == key), None)


def model_for_alias(alias: str) -> Component | None:
    """Find a speech model by the name used in settings, such as ``ggml:large-v3``."""

    normalized = (alias or "").strip().lower()
    if not normalized:
        return None
    for item in models() + _RETIRED_MODELS:
        if normalized in (item.model_alias, item.key):
            return item
    return None


def preferred_engine() -> str:
    """Which model format suits this machine best."""

    from ..hardware import best_gpu

    return GGML if engine_component() and best_gpu() else CT2


def recommended_model_key(engine: str | None = None) -> str:
    chosen = engine or preferred_engine()
    return next(item.key for item in models(chosen) if item.recommended)


def recommended_translation_key() -> str:
    """The translator that fits this machine's graphics card."""

    from ..hardware import best_gpu

    gpu = best_gpu()
    for item in translation_models():
        if gpu and gpu.memory >= item.memory:
            return item.key
    return translation_models()[-1].key
