"""Translation back-ends.

All of them share one interface, :class:`~jp2subs.translation.base.Provider`:

* :class:`LocalProvider` runs a translation model on this computer through a
  private llama-server. No account, nothing sent anywhere.
* :class:`OpenAICompatibleProvider` asks a language model over the network, or
  one running in Ollama or LM Studio.
* :class:`DeepLProvider` uses DeepL with the user's own key.
* :class:`OfflineProvider` keeps the NLLB-200 model of earlier versions working.
"""
from __future__ import annotations

import re
import urllib.error
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path

from ..errtext import http_error_text, message_text
from ..runtime import download
from .base import CancelCheck, Context, TranslationError, blank_safe, check, pause
from .chat import ChatClient, Refused, Truncated
from .languages import SOURCE, Language
from .lines import LineTranslator, acceptable
from .server import LlamaServer

# -- a model on this computer ----------------------------------------------


@dataclass
class LocalProvider:
    """A translation model from the Components page.

    The larger model reads a whole stretch of dialogue at once, which makes for
    more natural lines. The small one starts inventing when asked to do that, so
    it gets one line at a time with the dialogue before it as background. Either
    way a line that comes back unusable is asked for again on its own.
    """

    binary: Path
    model: Path
    #: Lines per request. 1 asks for each line separately.
    scene: int = 1
    cpu_only: bool = False
    keep_honorifics: bool = True
    on_log: Callable[[str], None] | None = None
    name: str = "local"
    batch_size: int = 12
    #: Lines given up on during the last call, as (Japanese, reason).
    failures: list[tuple[str, str]] = field(default_factory=list)
    _server: LlamaServer | None = field(default=None, init=False, repr=False)

    #: From the model card; the seed makes a second run give the same file.
    SAMPLING = {"top_p": 0.6, "top_k": 20, "repeat_penalty": 1.05, "min_p": 0, "seed": 42}
    #: Earlier lines shown as background.
    REMEMBER = 5

    def start(self, is_cancelled: CancelCheck | None = None) -> LlamaServer:
        log = self.on_log or (lambda _line: None)
        if self._server is None:
            self._server = LlamaServer(self.binary, self.model, cpu_only=self.cpu_only, on_log=log)
        if not self._server.running:
            log("Loading the translation model...")
            self._server.start(is_cancelled)
            log(f"Translating on {self._server.device}.")
        return self._server

    def recipe(self, names: Sequence[tuple[str, str]], synopsis: str) -> tuple:
        # The name of the file only: its folder changes with a move or a drive letter.
        return self.name, self.model.name, self.scene > 1 and self.keep_honorifics, names, synopsis

    def close(self) -> None:
        if self._server is not None:
            self._server.stop()
            self._server = None

    def translate(
        self,
        lines: Sequence[str],
        target: Language,
        *,
        context: Context | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[str]:
        if not any(line.strip() for line in lines):
            return [""] * len(lines)
        server = self.start(is_cancelled)
        while True:
            try:
                return self._translate(server, lines, target, context or Context(), is_cancelled)
            except TranslationError:
                # A graphics driver can crash in the middle of a file.
                if server.running or not server.restart(is_cancelled):
                    raise

    def _translate(
        self,
        server: LlamaServer,
        lines: Sequence[str],
        target: Language,
        context: Context,
        is_cancelled: CancelCheck | None,
    ) -> list[str]:
        self.failures = []
        payload, indexes = blank_safe(lines)
        results = [""] * len(lines)
        client = ChatClient(
            server.base_url, "local", server.key, temperature=0.7, extras=dict(self.SAMPLING), max_tokens=2000
        )
        known: dict[int, str] = {}
        if self.scene > 1:
            whole = LineTranslator(client, keep_honorifics=self.keep_honorifics, rescue=False)
            answers = whole.translate(lines, target, context=context, is_cancelled=is_cancelled)
            known = {index: text for index, text in enumerate(answers) if text}
        history = list(context.before)
        for index, line in zip(indexes, payload, strict=True):
            check(is_cancelled)
            text = known.get(index) or self._one(client, line, target, context, history, is_cancelled)
            if text:
                results[index] = text
                history.append((line, text))
            else:
                self.failures.append((line, "no usable translation came back"))
        return results

    def _one(
        self,
        client: ChatClient,
        line: str,
        target: Language,
        context: Context,
        history: list[tuple[str, str]],
        is_cancelled: CancelCheck | None,
    ) -> str:
        """Translate one line, with a second, plainer try when the first is unusable."""

        attempts = (
            self.prompt(line, target, context, history[-self.REMEMBER :]),
            self.prompt(line, target, Context(glossary=context.glossary), []),
        )
        for prompt in attempts:
            try:
                answer = client.complete([{"role": "user", "content": prompt}], is_cancelled=is_cancelled)
            except (Truncated, Refused):
                continue
            text = " ".join(answer.split())
            if acceptable(line, text, target):
                return text
        return ""

    @staticmethod
    def prompt(
        line: str, target: Language, context: Context, history: Sequence[tuple[str, str]]
    ) -> str:
        """The request in the wording the Hy-MT3 model card documents."""

        language = target.prompt_name
        parts = []
        terms = context.terms_for([line])
        if terms:
            listed = "\n".join(f"{source} translates to {word}" for source, word in terms)
            parts.append(f"Reference the following translations:\n{listed}\n\n")
        background = []
        if context.synopsis:
            background.append(context.synopsis)
        if history:
            background.append("Dialogue just before this line:")
            background += [f"{source} → {text}" for source, text in history]
        if background:
            parts.append("[Background Information]\n" + "\n".join(background) + "\n\n")
            parts.append(
                f"Please translate the following text into {language}, taking the provided background "
                f"information into consideration.\n\n[Source Text]\n{line}"
            )
        else:
            parts.append(
                f"Translate the following text into {language}. Note that you must ONLY output the "
                f"translated result without any additional explanation:\n\n{line}"
            )
        return "".join(parts)


# -- language models over the network --------------------------------------


class OpenAICompatibleProvider(LineTranslator):
    """Any OpenAI-style ``/chat/completions`` endpoint.

    Works with OpenAI, Gemini, OpenRouter, and local programs such as LM Studio
    or Ollama.
    """

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "https://api.openai.com/v1",
        model: str = "",
        *,
        extras: dict | None = None,
        temperature: float | None = None,
        batch_size: int = 25,
        keep_honorifics: bool = True,
    ):
        super().__init__(
            client=ChatClient(
                base_url=base_url,
                model=model,
                api_key=api_key.strip(),
                extras=dict(extras or {}),
                temperature=temperature,
            ),
            name="openai",
            batch_size=batch_size,
            keep_honorifics=keep_honorifics,
        )

    @property
    def endpoint(self) -> str:
        return self.client.endpoint


# -- DeepL -----------------------------------------------------------------


@dataclass
class DeepLProvider:
    """DeepL's REST API. Free keys end in ``:fx`` and use a different host."""

    api_key: str
    name: str = "deepl"
    #: DeepL accepts at most 50 texts in one request.
    batch_size: int = 40
    keep_honorifics: bool = True

    #: Languages DeepL does not take custom instructions for.
    _NO_INSTRUCTIONS = ("HI", "MS", "TL")

    @property
    def endpoint(self) -> str:
        host = "api-free.deepl.com" if self.api_key.strip().endswith(":fx") else "api.deepl.com"
        return f"https://{host}/v2/translate"

    def close(self) -> None:
        pass

    def recipe(self, names: Sequence[tuple[str, str]], synopsis: str) -> tuple:
        return self.name, self.keep_honorifics  # neither names nor synopsis are sent

    def translate(
        self,
        lines: Sequence[str],
        target: Language,
        *,
        context: Context | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[str]:
        if not self.api_key.strip():
            raise TranslationError("A DeepL API key is required. Add one in Settings.")
        if not target.deepl:
            raise TranslationError(f"DeepL does not offer {target.name}. Pick another language or engine.")

        context = context or Context()
        payload, indexes = blank_safe(lines)
        results = [""] * len(lines)
        for start in range(0, len(payload), self.batch_size):
            check(is_cancelled)
            chunk = payload[start : start + self.batch_size]
            before = [source for source, _ in context.before] + payload[max(0, start - 10) : start]
            after = payload[start + len(chunk) : start + len(chunk) + 5] or list(context.after)
            translated = self._request(chunk, target, [*before[-10:], *chunk, *after[:5]], is_cancelled)
            if len(translated) != len(chunk):
                raise TranslationError("DeepL answered with a different number of lines than it was sent.")
            for index, text in zip(indexes[start : start + len(chunk)], translated, strict=True):
                results[index] = " ".join(text.split())
        return results

    def _request(
        self, chunk: list[str], target: Language, scene: list[str], is_cancelled: CancelCheck | None
    ) -> list[str]:
        body: dict = {
            "text": chunk,
            "source_lang": SOURCE.deepl,
            "target_lang": target.deepl,
            # Each text is translated on its own; this is what lets DeepL see
            # the conversation. It is not billed.
            "context": "\n".join(scene),
            "model_type": "quality_optimized",
            "split_sentences": "0",
            "preserve_formatting": True,
        }
        if self.keep_honorifics and target.deepl not in self._NO_INSTRUCTIONS:
            body["custom_instructions"] = [
                "This is subtitle dialogue. Keep it natural and concise.",
                "Keep Japanese honorifics such as -san, -chan and -senpai.",
            ]
        headers = {"Authorization": f"DeepL-Auth-Key {self.api_key.strip()}"}
        for attempt in range(5):
            check(is_cancelled)
            try:
                data = download.post_json(self.endpoint, body, headers=headers, timeout=120)
            except urllib.error.HTTPError as exc:
                if exc.code == 400 and "custom_instructions" in body:
                    del body["custom_instructions"]  # not part of every plan
                    continue
                if exc.code in (429, 500, 502, 503, 504, 529) and attempt < 4:
                    pause(1.5 * 2**attempt, is_cancelled)
                    continue
                raise TranslationError(f"DeepL: {http_error_text(exc)}") from exc
            except (urllib.error.URLError, ConnectionError, TimeoutError, HTTPException) as exc:
                if attempt < 3:
                    pause(2.0 * (attempt + 1), is_cancelled)
                    continue
                raise TranslationError(f"DeepL: {message_text(exc)}") from exc
            return [str(item.get("text") or "") for item in data.get("translations") or []]
        raise TranslationError("DeepL is busy. Try again in a few minutes.")


# -- NLLB-200, from earlier versions ---------------------------------------


@dataclass
class OfflineProvider:
    """NLLB-200 through CTranslate2, for people who still have it installed."""

    model_dir: Path
    device: str = "auto"
    compute_type: str = "auto"
    beam_size: int = 4
    name: str = "offline"
    batch_size: int = 16
    _translator: object | None = field(default=None, init=False, repr=False)
    _tokenizer: object | None = field(default=None, init=False, repr=False)

    def _load(self) -> tuple[object, object]:
        if self._translator is not None and self._tokenizer is not None:
            return self._translator, self._tokenizer

        try:
            import ctranslate2
            from tokenizers import Tokenizer
        except ImportError as exc:  # pragma: no cover - bundled with the app
            raise TranslationError(
                "The NLLB translator needs ctranslate2 and tokenizers. Install them with "
                "'pip install \"jp2subs[asr]\"', or use the packaged build which bundles both."
            ) from exc

        model_dir = Path(self.model_dir)
        tokenizer_path = model_dir / "tokenizer.json"
        if not tokenizer_path.exists():
            raise TranslationError(f"The translation model at {model_dir} has no tokenizer.json.")

        device = self.device
        if device == "auto":
            from ..asr.faster import cuda_available

            device = "cuda" if cuda_available() else "cpu"
        compute_type = self.compute_type
        if compute_type == "auto":
            compute_type = "float16" if device == "cuda" else "int8"

        try:
            translator = ctranslate2.Translator(str(model_dir), device=device, compute_type=compute_type)
        except Exception:
            if device == "cpu":
                raise
            translator = ctranslate2.Translator(str(model_dir), device="cpu", compute_type="int8")

        self._translator = translator
        self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
        return self._translator, self._tokenizer

    def recipe(self, names: Sequence[tuple[str, str]], synopsis: str) -> tuple:
        return self.name, Path(self.model_dir).name

    def close(self) -> None:
        """Release the model so a long queue does not hold gigabytes of RAM."""

        self._translator = None
        self._tokenizer = None

    def translate(
        self,
        lines: Sequence[str],
        target: Language,
        *,
        context: Context | None = None,
        is_cancelled: CancelCheck | None = None,
    ) -> list[str]:
        check(is_cancelled)
        payload, indexes = blank_safe(lines)
        results = [""] * len(lines)
        if not payload:
            return results

        translator, tokenizer = self._load()
        # The model expects the source language as the first token; the
        # tokenizer file writes English there unless told otherwise.
        batch = [_with_source(tokenizer.encode(line).tokens) for line in payload]  # type: ignore[attr-defined]
        outputs = translator.translate_batch(  # type: ignore[attr-defined]
            batch,
            target_prefix=[[target.nllb]] * len(batch),
            beam_size=self.beam_size,
            max_batch_size=16,
            no_repeat_ngram_size=3,
        )
        for position, output in zip(indexes, outputs, strict=True):
            tokens = list(output.hypotheses[0])
            if tokens and tokens[0] == target.nllb:
                tokens = tokens[1:]
            ids = [tokenizer.token_to_id(token) for token in tokens]  # type: ignore[attr-defined]
            results[position] = tokenizer.decode([i for i in ids if i is not None]).strip()  # type: ignore[attr-defined]
        return results


_FLORES = re.compile(r"^[a-z]{3}_[A-Z][a-z]{3}$")


def _with_source(tokens: list[str]) -> list[str]:
    body = [token for token in tokens if not _FLORES.match(token) and token != "</s>"]
    return [SOURCE.nllb, *body, "</s>"]
