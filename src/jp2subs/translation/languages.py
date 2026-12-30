"""Target languages, with the code each engine expects.

Keys are the codes jp2subs uses in ``Segment.translations`` and in output file
names (``subs_pt-BR.srt``). NLLB uses FLORES-200 codes; DeepL uses its own;
language models are simply told the English name.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Language:
    code: str
    name: str
    #: FLORES-200 code used by the NLLB model of earlier versions.
    nllb: str
    #: DeepL target code, empty when DeepL does not offer the language.
    deepl: str = ""
    #: What to call the language in a prompt, when its display name is not it.
    prompt: str = ""
    #: ISO 639-2 code, which is what media players read from a video file.
    iso3: str = ""

    @property
    def label(self) -> str:
        return f"{self.name} ({self.code})"

    @property
    def prompt_name(self) -> str:
        return self.prompt or self.name


SOURCE = Language(code="ja", name="Japanese", nllb="jpn_Jpan", deepl="JA", iso3="jpn")

# DeepL codes checked against its published language table on 2026-12-22.
LANGUAGES: tuple[Language, ...] = (
    Language("en", "English", "eng_Latn", "EN-US", iso3="eng"),
    Language("pt-BR", "Portuguese (Brazil)", "por_Latn", "PT-BR", "Brazilian Portuguese", "por"),
    Language("pt", "Portuguese (Europe)", "por_Latn", "PT-PT", "European Portuguese", "por"),
    Language("es", "Spanish", "spa_Latn", "ES", iso3="spa"),
    Language("fr", "French", "fra_Latn", "FR", iso3="fra"),
    Language("de", "German", "deu_Latn", "DE", iso3="deu"),
    Language("it", "Italian", "ita_Latn", "IT", iso3="ita"),
    Language("nl", "Dutch", "nld_Latn", "NL", iso3="nld"),
    Language("pl", "Polish", "pol_Latn", "PL", iso3="pol"),
    Language("ru", "Russian", "rus_Cyrl", "RU", iso3="rus"),
    Language("uk", "Ukrainian", "ukr_Cyrl", "UK", iso3="ukr"),
    Language("cs", "Czech", "ces_Latn", "CS", iso3="ces"),
    Language("sv", "Swedish", "swe_Latn", "SV", iso3="swe"),
    Language("da", "Danish", "dan_Latn", "DA", iso3="dan"),
    Language("fi", "Finnish", "fin_Latn", "FI", iso3="fin"),
    Language("nb", "Norwegian", "nob_Latn", "NB", "Norwegian Bokmål", "nob"),
    Language("el", "Greek", "ell_Grek", "EL", iso3="ell"),
    Language("hu", "Hungarian", "hun_Latn", "HU", iso3="hun"),
    Language("ro", "Romanian", "ron_Latn", "RO", iso3="ron"),
    Language("tr", "Turkish", "tur_Latn", "TR", iso3="tur"),
    Language("ar", "Arabic", "arb_Arab", "AR", iso3="ara"),
    Language("he", "Hebrew", "heb_Hebr", "HE", iso3="heb"),
    Language("hi", "Hindi", "hin_Deva", "HI", iso3="hin"),
    Language("th", "Thai", "tha_Thai", "TH", iso3="tha"),
    Language("vi", "Vietnamese", "vie_Latn", "VI", iso3="vie"),
    Language("id", "Indonesian", "ind_Latn", "ID", iso3="ind"),
    Language("ms", "Malay", "zsm_Latn", "MS", iso3="msa"),
    Language("fil", "Filipino", "tgl_Latn", "TL", iso3="fil"),
    Language("ko", "Korean", "kor_Hang", "KO", iso3="kor"),
    Language("zh-Hans", "Chinese (Simplified)", "zho_Hans", "ZH-HANS", "Simplified Chinese", "zho"),
    Language("zh-Hant", "Chinese (Traditional)", "zho_Hant", "ZH-HANT", "Traditional Chinese", "zho"),
    Language("ja", "Japanese", "jpn_Jpan", "JA", iso3="jpn"),
)

_BY_CODE = {item.code.lower(): item for item in LANGUAGES}


def get(code: str) -> Language | None:
    """Look a language up by code, tolerating case and underscores."""

    if not code:
        return None
    normalized = code.strip().lower().replace("_", "-")
    found = _BY_CODE.get(normalized)
    if found:
        return found
    # Accept a bare 'zh' or 'pt' style code by falling back to the first variant.
    base = normalized.split("-", 1)[0]
    return next((item for item in LANGUAGES if item.code.lower().split("-", 1)[0] == base), None)


def resolve_many(codes) -> list[Language]:
    """Map a list of codes to languages, skipping anything unrecognised."""

    resolved: list[Language] = []
    for code in codes or []:
        language = get(str(code))
        if language and language not in resolved:
            resolved.append(language)
    return resolved


def deepl_supported() -> tuple[Language, ...]:
    return tuple(item for item in LANGUAGES if item.deepl)


def from_file_name(name: str) -> Language | None:
    """Language of a subtitle file such as ``subs_pt-BR.srt`` or ``Movie.en.srt``."""

    stem = name.rsplit(".", 1)[0]
    stem = stem.removesuffix("_bilingual").removesuffix(".bilingual")
    for separator in ("_", "."):
        candidate = stem.rsplit(separator, 1)[-1] if separator in stem else ""
        found = _BY_CODE.get(candidate.lower())
        if found:
            return found
    return None
