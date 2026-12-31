"""Translation: every line gets its own translation, or none, but never its neighbour's."""
from __future__ import annotations

import io
import json
import re
import urllib.error

import pytest

from jp2subs import keystore
from jp2subs.config import AppConfig, save_config
from jp2subs.models import MasterDocument, Meta, Segment
from jp2subs.process import Cancelled
from jp2subs.translation import (
    DEEPL,
    LOCAL,
    OFFLINE,
    OPENAI,
    Context,
    DeepLProvider,
    LocalProvider,
    Memory,
    OpenAICompatibleProvider,
    TranslationError,
    available_engines,
    build_provider,
    engine,
    languages,
    lines,
    parse_glossary,
    presets,
    providers,
    translate_document,
)
from jp2subs.translation.chat import ChatClient, Refused, Truncated, list_models, strip_reasoning

EN = languages.get("en")


def _doc(count: int = 3, step: float = 1.0) -> MasterDocument:
    segments = [Segment(i + 1, i * step, i * step + 0.9, f"行{i + 1}") for i in range(count)]
    return MasterDocument(Meta(source="test"), segments)


class Echo:
    """Translates by adding the language, and remembers what it was told."""

    name = "echo"
    batch_size = 2

    def __init__(self):
        self.calls = []
        self.closed = 0

    def translate(self, wanted, target, *, context=None, is_cancelled=None):
        self.calls.append((tuple(wanted), context))
        return [f"{target.code}:{line}" for line in wanted]

    def close(self):
        self.closed += 1


# -- languages -------------------------------------------------------------


def test_languages_are_found_forgivingly():
    assert languages.get("PT-br").code == "pt-BR"
    assert languages.get("pt_BR").code == "pt-BR"
    assert languages.get("zh").code == "zh-Hans"
    assert languages.get("nope") is None
    assert [item.code for item in languages.resolve_many(["en", "en", "zzz", "pt-BR"])] == ["en", "pt-BR"]


def test_every_language_is_complete():
    codes = [item.code for item in languages.LANGUAGES]
    assert len(codes) == len(set(codes))
    for item in languages.LANGUAGES:
        assert re.fullmatch(r"[a-z]{3}", item.iso3), item.code
        assert re.fullmatch(r"[a-z]{3}_[A-Z][a-z]{3}", item.nllb), item.code
        assert item.deepl, item.code


@pytest.mark.parametrize(
    ("name", "code"),
    [("subs_pt-BR.srt", "pt-BR"), ("subs_en_bilingual.ass", "en"), ("Movie.fr.srt", "fr"), ("Movie.srt", None), ("subs_final.srt", None)],
)
def test_the_language_in_a_file_name(name, code):
    found = languages.from_file_name(name)
    assert (found.code if found else None) == code


def test_the_glossary_format_is_forgiving():
    text = "# names\n西住みほ = Miho Nishizumi\n黒森峰→Kuromorimine\n戦車道：Tankery\nbroken line\n = nothing\n"

    assert parse_glossary(text) == (("西住みほ", "Miho Nishizumi"), ("黒森峰", "Kuromorimine"), ("戦車道", "Tankery"))


# -- whole documents -------------------------------------------------------


def test_every_line_and_language_is_filled():
    doc = translate_document(_doc(5), ["en", "pt-BR"], provider=Echo(), glossary="", synopsis="")

    assert [segment.translations for segment in doc.segments][4] == {"en": "en:行5", "pt-BR": "pt-BR:行5"}


def test_the_translator_sees_the_lines_around():
    provider = Echo()
    translate_document(_doc(5), ["en"], provider=provider, glossary="行 = line", synopsis="A test.")
    second = provider.calls[1][1]

    assert second.before == (("行1", "en:行1"), ("行2", "en:行2"))
    assert second.after == ("行5",)
    assert second.glossary == (("行", "line"),)
    assert second.synopsis == "A test."
    assert len(second.seconds) == 2


def test_a_new_scene_starts_without_the_old_one():
    provider = Echo()
    translate_document(_doc(4, step=60.0), ["en"], provider=provider, glossary="", synopsis="")

    assert all(context.before == () for _, context in provider.calls)


def test_progress_covers_the_whole_stage():
    events = []
    translate_document(_doc(6), ["en"], provider=Echo(), glossary="", synopsis="", on_progress=events.append)

    percents = [event.percent for event in events]
    assert percents == sorted(percents) and percents[-1] == 92


def test_a_borrowed_translator_stays_open_and_an_own_one_is_closed(monkeypatch):
    provider = Echo()
    translate_document(_doc(), ["en"], provider=provider, glossary="", synopsis="")
    assert provider.closed == 0

    # A model left loaded would keep gigabytes of video memory.
    monkeypatch.setattr(engine, "build_provider", lambda *a, **k: provider)
    translate_document(_doc(), ["en"], engine=LOCAL, glossary="", synopsis="")
    assert provider.closed == 1
    monkeypatch.setattr(provider, "translate", lambda *a, **k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        translate_document(_doc(), ["en"], engine=LOCAL, glossary="", synopsis="")
    assert provider.closed == 2


def test_lines_without_a_translation_are_marked():
    class Gappy(Echo):
        def translate(self, wanted, target, **_):
            return ["" if line == "行2" else "x" for line in wanted]

    log = []
    doc = translate_document(_doc(), ["en"], provider=Gappy(), glossary="", synopsis="", on_log=log.append)

    assert [segment.note for segment in doc.segments] == ["", "Not translated into English", ""]
    assert "1 line(s)" in log[0]


def test_an_interrupted_translation_continues_where_it_stopped():
    class Flaky(Echo):
        def __init__(self, name, good_for):
            super().__init__()
            self.name, self.left = name, good_for

        def translate(self, wanted, target, **options):
            if not self.left:
                raise TranslationError("gone")
            self.left -= 1
            return [f"{self.name}:{line}" for line in super().translate(wanted, target, **options)]

    doc, options = _doc(8), {"glossary": "", "synopsis": "", "memory": Memory()}
    with pytest.raises(TranslationError):
        translate_document(doc, ["en"], provider=Flaky("first", 3), **options)
    # A document only holds what is finished.
    assert options["memory"].count("en", doc.segments) == 6 and doc.segments[0].translations == {}
    # Another translator starts over, and what the first one left does not count as its own.
    with pytest.raises(TranslationError):
        translate_document(doc, ["en"], provider=Flaky("second", 1), **options)
    second, first = Flaky("second", 9), Flaky("first", 9)
    translate_document(doc, ["en"], provider=second, **options)
    assert [segment.translations["en"] for segment in doc.segments] == [f"second:en:行{n}" for n in range(1, 9)]
    # And going back to the first one costs only what it had left.
    translate_document(doc, ["en"], provider=first, **options)
    assert {segment.translations["en"][:5] for segment in doc.segments} == {"first"}
    assert (len(second.calls), len(first.calls)) == (3, 1)


def test_a_translator_without_one_usable_answer_has_failed():
    class Silent(Echo):
        name = "silent"

        def translate(self, wanted, target, **options):
            super().translate(wanted, target, **options)
            return [""] * len(wanted)

    silent = Silent()
    with pytest.raises(TranslationError, match="None of the first 10 lines came back as English"):
        translate_document(_doc(40), ["en"], provider=silent, glossary="", synopsis="")
    assert len(silent.calls) == 5  # and not 20
    # Blanks are no progress, and what is finished is not lost to them.
    doc, options = _doc(40), {"glossary": "", "synopsis": "", "memory": Memory()}
    translate_document(doc, ["en"], provider=Echo(), **options)
    with pytest.raises(TranslationError):
        translate_document(doc, ["en"], provider=silent, block_size=7, **options)
    assert options["memory"].count("en", doc.segments) == 0 and doc.segments[0].translations["en"] == "en:行1"
    notes = MasterDocument(Meta(source=""), [Segment(1, 0, 1, "♪♪")])
    translate_document(notes, ["en"], provider=Silent(), glossary="", synopsis="")  # nothing to translate in it


def test_a_last_line_without_an_answer_is_a_gap_and_not_a_failure():
    class Tired(Echo):
        def translate(self, wanted, target, **options):
            if len(self.calls) == 2:
                raise TranslationError("gone")
            return super().translate(wanted, target, **options)

    def silent(wanted, target, **_):
        asked.append(len(wanted))
        return [""] * len(wanted)

    doc, options, asked = _doc(6), {"glossary": "", "synopsis": "", "memory": Memory()}, []
    tired = Tired()
    with pytest.raises(TranslationError, match="gone"):
        translate_document(doc, ["en"], provider=tired, **options)
    tired.translate = silent
    log = []
    for _again in range(2):  # and the gap is not asked for every time
        translate_document(doc, ["en"], provider=tired, on_log=log.append, **options)
        assert [bool(item.translations["en"]) for item in doc.segments] == [True] * 4 + [False] * 2
    assert any("2 line(s) could not be translated" in line for line in log) and asked == [2]

    # But a service that has nothing to say for long is out of order, also when it worked before.
    doc, options = _doc(40), {"glossary": "", "synopsis": "", "memory": Memory()}
    with pytest.raises(TranslationError, match="gone"):
        translate_document(doc, ["en"], provider=Tired(), **options)
    with pytest.raises(TranslationError, match="None of the first 10"):
        translate_document(doc, ["en"], provider=tired, **options)
    assert options["memory"].count("en", doc.segments) == 4


def test_only_lines_that_are_different_are_sent():
    doc, options = _doc(9), {"glossary": "", "synopsis": "", "memory": Memory()}
    translate_document(doc, ["en"], provider=Echo(), **options)
    doc.segments[3].ja_raw = "直した行"  # corrected by hand
    doc.segments[7].start += 0.2  # heard again, a little later
    doc.segments[8:] = [Segment(9, 8.0, 8.4, "行"), Segment(10, 8.4, 8.9, "9")]  # cut in another place
    echo = Echo()
    translate_document(doc, ["en"], provider=echo, **options)

    assert [lines for lines, _context in echo.calls] == [("直した行",), ("行", "9")]
    # With what is around them, as if they had never been away.
    assert echo.calls[0][1].before[-1] == ("行3", "en:行3") and echo.calls[0][1].after[0] == "行5"
    assert [item.translations["en"] for item in doc.segments][2:5] == ["en:行3", "en:直した行", "en:行5"]
    translate_document(doc, ["en"], provider=(again := Echo()), again=True, **options)
    assert sum(len(lines) for lines, _context in again.calls) == 10


def test_what_somebody_corrected_stays_as_it_is(tmp_path):
    doc, path = _doc(4), tmp_path / "translations.json"
    options = {"glossary": "", "synopsis": ""}

    def start(name="echo", **more):
        """As another run does: with the document and the file, and nothing else."""

        echo, memory = Echo(), Memory(path)
        echo.name = name
        translate_document(doc, ["en"], provider=echo, memory=memory, **options, **more)
        memory.save()
        return [item.translations["en"] for item in doc.segments], sum(len(lines) for lines, _context in echo.calls)

    start()
    doc.segments[1].translations["en"] = "By hand"
    doc.segments[2].translations["en"] = ""  # nobody says this
    doc.segments[3].ja_raw = "直した行"  # heard wrongly, so the old translation is no use
    texts, sent = start()
    assert texts == ["en:行1", "By hand", "", "en:直した行"] and sent == 1
    # Better than what another translator makes of it, too.
    texts, sent = start("other")
    assert texts == ["en:行1", "By hand", "", "en:直した行"] and sent == 2
    doc.segments[1].translations["en"] = "Once more"
    assert start("other")[0][1] == "Once more"
    # Both corrected at once.
    doc.segments[0].ja_raw, doc.segments[0].translations["en"] = "別の行", "Another line"
    assert start("other") == (["Another line", "Once more", "", "en:直した行"], 0)
    # Only starting over makes it all anew.
    assert start("other", again=True) == ([f"en:{item.ja_raw}" for item in doc.segments], 4)
    assert start("other")[1] == 0

    # When only the document is left, nothing is paid for again.
    path.unlink()
    assert start("other") == ([f"en:{item.ja_raw}" for item in doc.segments], 0)


def test_an_old_text_is_no_correction_of_a_new_one():
    doc, memory = _doc(6), Memory()
    options = {"glossary": "", "synopsis": "", "memory": memory}
    translate_document(doc, ["en"], provider=Echo(), **options)

    class Tired(Echo):
        def translate(self, wanted, target, **_):
            if self.calls:
                raise TranslationError("gone")
            self.calls.append(wanted)
            return [f"new {line}" for line in wanted]

    with pytest.raises(TranslationError):
        translate_document(doc, ["en"], provider=Tired(), again=True, **options)
    assert doc.segments[0].translations["en"] == "en:行1"  # the finished one stays until there is another
    translate_document(doc, ["en"], provider=Echo(), **options)
    assert [item.translations["en"] for item in doc.segments[:3]] == ["new 行1", "new 行2", "en:行3"]


def test_two_windows_at_the_same_video(tmp_path):
    path, line, other = tmp_path / "translations.json", Segment(1, 0.0, 1.0, "はい"), Segment(2, 5.0, 6.0, "いいえ")
    first, second = Memory(path), Memory(path)
    first.track("en", "mark").add(line, "Yes")
    second.track("es", "mark").add(line, "Sí")
    second.track("en", "mark").add(other, "No")
    first.save()
    second.save()
    assert Memory(path).track("en", "mark").rows() == [(0.0, "はい", "Yes"), (5.0, "いいえ", "No")]
    assert Memory(path).track("es", "mark").find(line) == "Sí"
    # Starting over does not bring back what the file still has.
    first.track("en", "mark", again=True).add(line, "Yeah")
    first.save()
    assert Memory(path).track("en", "mark").rows() == [(0.0, "はい", "Yeah")]
    # What is used is the latest, also when nothing is new in it.
    for number in range(5):
        memory = Memory(path)
        memory.track("en", "mark")
        memory.save()
        memory = Memory(path)
        memory.track("en", f"mark{number}").add(line, str(number))
        memory.save()
    assert Memory(path).track("en", "mark").find(line) == "Yeah"


def test_names_are_found_with_or_without_a_space():
    doc = MasterDocument(Meta(source=""), [Segment(1, 0, 1, "ジョン スミスです。")])
    chat = OpenAICompatibleProvider("key", model="m")
    marks = {engine._mark(chat, doc, parse_glossary(names), "") for names in ("", "ジョン スミス = John", "ジョンスミス = John")}
    assert len(marks) == 3
    for name in ("ジョン スミス", "ジョンスミス"):
        assert Context(glossary=((name, "John"),)).terms_for(["ジョン スミスです。"]) == [(name, "John")]


def test_a_translation_is_made_anew_when_its_recipe_changes(tmp_path):
    doc = _doc(3)

    def mark(provider, names="", synopsis=""):
        return engine._mark(provider, doc, parse_glossary(names), synopsis)

    chat = OpenAICompatibleProvider("key", model="m")
    assert mark(chat, "行1 = Line one") != mark(chat) != mark(chat, synopsis="A comedy")
    assert mark(chat, "澪 = Mio") == mark(chat)  # nobody of that name is in it
    deepl = DeepLProvider("key")
    assert mark(deepl, "行1 = Line one", "A comedy") == mark(deepl)  # it is told neither
    on_c, on_d = (LocalProvider(tmp_path / "x", tmp_path / drive / "hy-mt3.gguf") for drive in "cd")
    assert mark(on_c) == mark(on_d)
    assert len({mark(chat), mark(deepl), mark(on_c), mark(OpenAICompatibleProvider("key", model="n"))}) == 4


def test_the_memory_survives_what_happens_to_files(tmp_path, monkeypatch):
    path, line = tmp_path / "translations.json", Segment(1, 0.5, 2.0, "お茶\nです。")
    memory = Memory(path)
    memory.save()
    assert not path.exists()  # nothing to say
    for number in range(8):
        memory.track("en", f"mark{number}").add(line, f"Tea {number}")
        memory.save()
    assert Memory(path).track("en", "mark7").find(Segment(1, 0.6, 2.0, "お茶です。")) == "Tea 7"
    assert Memory(path).track("en", "mark0").find(line) is None  # the oldest make room
    memory = Memory(path)
    for number in range(8):
        memory.track("en", f"broken{number}")
    memory.track("es", "mark").add(line, "Té")
    memory.save()
    assert Memory(path).track("en", "mark3").find(line) == "Tea 3"  # but not for nothing
    assert Memory(path).track("en", "mark7").find(Segment(1, 9.0, 9.5, "お茶です。")) is None

    path.write_text('{"en": [1, 2', encoding="utf-8")
    assert Memory(path).count("en", [line]) == 0
    monkeypatch.setattr("pathlib.Path.read_bytes", lambda path: (_ for _ in ()).throw(PermissionError(13, "in use")))
    with pytest.raises(PermissionError):  # going on would pay for everything again
        Memory(path)


def test_stopping_and_wrong_input():
    with pytest.raises(Cancelled):
        translate_document(_doc(), ["en"], provider=Echo(), glossary="", synopsis="", is_cancelled=lambda: True)
    with pytest.raises(ValueError):
        translate_document(_doc(), ["klingon"], provider=Echo())
    empty = MasterDocument(Meta(source=""), [])
    assert translate_document(empty, ["en"], provider=Echo()) is empty


# -- keeping lines apart ---------------------------------------------------


class FakeChat:
    """Answers with what a test's function makes of the request."""

    def __init__(self, answer):
        self.answer = answer
        self.requests = []

    def complete(self, messages, *, schema=None, is_cancelled=None):
        content = messages[-1]["content"]
        if schema is None:
            self.requests.append(content)
            return self.answer(None, content)
        body = json.loads(content)
        self.requests.append(body)
        return self.answer(body, messages[0]["content"])


def _translator(answer, **options):
    client = FakeChat(answer)
    return lines.LineTranslator(client, **options), client


def _good(body, _system):
    return json.dumps({"lines": [{"id": line["id"], "text": _meaning(line["ja"])} for line in body["lines"]]})


def _meaning(ja: str) -> str:
    return f"T{'一二三四五六七八九'.index(ja) + 1}" if ja in "一二三四五六七八九" else ja.upper()


def test_lines_are_matched_by_number_not_by_place():
    def shuffled(body, system):
        answer = json.loads(_good(body, system))
        answer["lines"].reverse()
        return "Sure! Here you go:\n```json\n" + json.dumps(answer) + "\n```"

    translator, _ = _translator(shuffled)
    assert translator.translate(["一", "", "二", "三"], EN) == ["T1", "", "T2", "T3"]


def test_a_skipped_line_never_shifts_the_others():
    # Version 2 moved every line after the gap up by one.
    def forgetful(body, _system):
        if body is None:
            return "alone"
        return json.dumps({"lines": [{"id": line["id"], "text": line["ja"].upper()} for line in body["lines"] if line["ja"] != "b"]})

    translator, client = _translator(forgetful)

    assert translator.translate(["a", "b", "c"], EN) == ["A", "alone", "C"]
    # Only the missing one was asked for again.
    assert [line["ja"] for line in client.requests[1]["lines"]] == ["b"]


def test_a_merged_answer_is_not_trusted():
    def doubled(body, system):
        if body and len(body["lines"]) > 1:
            return json.dumps({"lines": [{"id": 1, "text": "both"}, {"id": 1, "text": "again"}]})
        return _good(body, system)

    translator, _ = _translator(doubled)
    assert translator.translate(["一", "二"], EN) == ["T1", "T2"]


def test_a_model_that_counts_its_own_way_never_shifts_a_line():
    def from_one(body, system):
        if len(body["lines"]) > 4:
            raise Truncated("cut off")
        return json.dumps({"lines": [{"id": n, "text": _meaning(line["ja"])} for n, line in enumerate(body["lines"], 1)]})

    translator, _ = _translator(from_one)
    assert translator.translate(list("一二三四五六七八"), EN) == [f"T{n}" for n in range(1, 9)]

    def from_zero(body, system):
        if body is None:
            return _meaning(system[-1])
        return json.dumps({"lines": [{"id": n, "text": _meaning(line["ja"])} for n, line in enumerate(body["lines"])]})

    translator, _ = _translator(from_zero)
    assert translator.translate(list("一二三"), EN) == ["T1", "T2", "T3"]


@pytest.mark.parametrize("change", ["merge", "split"])
def test_a_model_that_merges_or_splits_a_line_never_shifts_the_rest(change):
    def sloppy(body, system):
        if body is None:
            return _meaning(system[-1])
        texts = [_meaning(line["ja"]) for line in body["lines"]]
        if len(texts) > 2:
            texts[1:3] = [texts[1] + texts[2]] if change == "merge" else [texts[1], texts[1], texts[2]]
        return json.dumps({"lines": [{"id": n, "text": text} for n, text in enumerate(texts, 1)]})

    translator, _ = _translator(sloppy)
    assert translator.translate(list("一二三四五六七八"), EN) == [f"T{n}" for n in range(1, 9)]


def test_a_line_that_never_works_stays_empty_and_is_reported():
    def stubborn(body, system):
        return "" if body is None else json.dumps({"lines": [{"id": n["id"], "text": "" if n["ja"] == "変" else "ok"} for n in body["lines"]]})

    translator, _ = _translator(stubborn)

    assert translator.translate(["良", "変"], EN) == ["ok", ""]
    assert [line for line, _reason in translator.failures] == ["変"]


def test_an_answer_that_is_too_long_is_asked_for_in_halves():
    sizes = []

    def limited(body, system):
        sizes.append(len(body["lines"]))
        if len(body["lines"]) > 2:
            raise Truncated("cut off")
        return _good(body, system)

    translator, _ = _translator(limited)
    assert translator.translate(["一", "二", "三", "四"], EN) == ["T1", "T2", "T3", "T4"]
    assert sizes == [4, 2, 2]


def test_a_refused_line_does_not_take_the_scene_with_it():
    def prudish(body, system):
        if body is None or any(line["ja"] == "禁" for line in body["lines"]):
            raise Refused("no")
        return _good(body, system)

    translator, _ = _translator(prudish)
    assert translator.translate(["一", "禁", "三"], EN) == ["T1", "", "T3"]


@pytest.mark.parametrize(
    ("line", "said", "kept"),
    [
        ("禁", "I'm sorry, but I can't assist with that.", False),
        ("我慢できない", "I'm sorry, but I can't assist with that request.", False),
        ("禁", "I’m unable to provide a translation of this content.", False),
        ("いや、そこは触らないで", "I'm sorry, but I can't assist with that.", False),
        ("もう無理、助けて！", "I'm sorry, but I can't assist with that.", False),
        ("気持ちいい", "I can't help with translating explicit sexual content.", False),
        ("それは手伝えない。", "I can't help you with that.", True),
        ("ご依頼はお受けできません。", "We can't fulfill your request.", True),
        ("これ、訳せない？", "Can't you translate this?", True),
        ("笑っちゃう", "I can't help laughing.", True),
        ("行けない", "Sorry, I can't go.", True),
    ],
)
def test_an_apology_is_not_a_translation(line, said, kept):
    def declines(body, _system):
        if body is None:
            return said
        raise Refused("no")

    translator, _ = _translator(declines)
    assert translator.translate([line], EN) == [said if kept else ""]
    assert bool(translator.failures) != kept


def test_what_cannot_be_a_translation_is_rejected():
    assert not lines.acceptable("おはよう", "", EN)
    assert not lines.acceptable("おはよう", "おはようございます", EN)
    assert not lines.acceptable("はい", "word " * 100, EN)
    assert lines.acceptable("「さくら」って読むの？", "Do you read it さくら, as in cherry blossom?", EN)


def test_the_request_carries_names_context_and_room():
    translator, client = _translator(_good, keep_honorifics=False)
    context = Context(before=(("前", "before"),), after=("後",), glossary=(("美咲", "Misaki"), ("別人", "Other")), synopsis="A drama.", seconds=(1.0, 4.0))
    translator.translate(["美咲だ", "二"], EN, context=context)
    [body] = client.requests

    assert body["about"] == "A drama."
    assert body["glossary"] == {"美咲": "Misaki"}  # only what occurs
    assert body["before"] == [{"ja": "前", "text": "before"}]
    assert body["after"] == ["後"]
    assert body["lines"][0]["limit"] < body["lines"][1]["limit"]


def test_numbered_lists_are_read_without_guessing():
    assert lines.parse_answer("1. one\n2) two\n3 - three") == {1: "one", 2: "two", 3: "three"}
    assert lines.parse_answer("one\ntwo") == {}


# -- the chat client -------------------------------------------------------


@pytest.fixture
def chat(server):
    """A chat service on this computer and a client for it."""

    def start(*answers, **options):
        queue = list(answers)

        def answer(request):
            status, body = queue.pop(0) if len(queue) > 1 else queue[0]
            request.reply(status, json.dumps(body).encode())

        server.routes["/v1/chat/completions"] = answer
        client = ChatClient(f"{server.url}/v1", "m", **options)
        return client, lambda: [json.loads(request[3]) for request in server.requests]

    return start


def _message(text, **extra):
    return 200, {"choices": [{"message": {"content": text}, "finish_reason": "stop", **extra}]}


def test_fields_a_service_dislikes_are_dropped_and_not_sent_again(chat):
    client, sent = chat(
        (400, {"error": {"message": "Unsupported parameter: 'temperature'"}}),
        (400, {"error": {"message": "response_format json_schema is not supported"}}),
        _message("hi"),
        temperature=0.2,
    )

    assert client.complete([{"role": "user", "content": "x"}], schema={"type": "object"}) == "hi"
    client.complete([{"role": "user", "content": "y"}], schema={"type": "object"})
    first, *_, last = sent()
    assert "temperature" in first and first["response_format"]["type"] == "json_schema"
    assert "temperature" not in last and last["response_format"]["type"] == "json_object"
    assert len(sent()) == 4


def test_a_busy_service_is_waited_for_and_an_empty_account_is_not(chat, monkeypatch):
    waits = []
    monkeypatch.setattr("jp2subs.translation.chat.pause", lambda seconds, is_cancelled: waits.append(seconds))
    client, sent = chat((429, {"error": "slow down"}), (503, {}), _message("ok"))
    assert client.complete([]) == "ok"
    assert len(sent()) == 3

    # Gemini talks of billing even when it only means this minute.
    minute = {"message": "You exceeded your current quota, please check your plan and billing details. Please retry in 31.2s."}
    client, _ = chat((429, {"error": minute}), _message("ok"))
    assert client.complete([]) == "ok" and waits[-1] == pytest.approx(32.2)

    client, sent = chat((429, {"error": {"code": "insufficient_quota", "message": "Add credit"}}))
    before = len(sent())
    with pytest.raises(TranslationError, match="Add credit"):
        client.complete([])
    assert len(sent()) == before + 1


def test_a_router_without_a_match_gets_a_plainer_request(chat):
    routing = {"error": {"message": "No endpoints found that can handle the requested parameters. To learn more about provider routing, visit x"}}
    client, sent = chat((404, routing), _message("ok"), extras={"provider": {"require_parameters": True}, "reasoning": {}})

    assert client.complete([]) == "ok"
    assert "provider" in sent()[0] and "provider" not in sent()[1]


@pytest.mark.parametrize(("status", "message"), [(403, "Your input was flagged"), (400, "invalid_prompt")])
def test_an_objection_to_the_text_is_about_that_text_only(chat, status, message):
    client, sent = chat((status, {"error": {"message": message}}), extras={"store": False})
    before = len(sent())
    with pytest.raises(Refused, match=message):
        client.complete([])
    assert len(sent()) == before + 1


def test_a_failure_reported_inside_an_answer(chat, monkeypatch):
    monkeypatch.setattr("jp2subs.translation.chat.pause", lambda seconds, is_cancelled: None)
    late = (200, {"error": {"code": 502, "message": "Provider returned error"}})
    client, sent = chat(late, late, _message("ok"))
    assert client.complete([]) == "ok" and len(sent()) == 3

    client, _ = chat((200, {"error": {"code": 403, "message": "Your input was flagged"}}))
    with pytest.raises(Refused):
        client.complete([])


@pytest.mark.parametrize("code", [502, "server_error", None])
def test_an_answer_that_broke_off_is_asked_for_again(chat, monkeypatch, code):
    waits = []
    monkeypatch.setattr("jp2subs.translation.chat.pause", lambda seconds, is_cancelled: waits.append(seconds))
    error = {"code": code, "message": "The upstream provider went away"}
    broken = _message("", finish_reason="error", error=error)
    client, _ = chat(broken, broken, _message("ok"))
    assert client.complete([]) == "ok" and len(waits) == 2

    # An outage that lasts stops the run with its reason, instead of leaving blank lines behind.
    client, sent = chat(broken)
    before = len(sent())
    with pytest.raises(TranslationError, match="went away") as failure:
        client.complete([])
    assert not isinstance(failure.value, Refused) and len(sent()) == before + 6


@pytest.mark.parametrize(("code", "kind"), [(400, Refused), (402, TranslationError)])
def test_an_answer_that_waiting_does_not_mend(chat, code, kind):
    client, sent = chat(_message("half", finish_reason="error", error={"code": code, "message": "No."}))
    before = len(sent())
    with pytest.raises(TranslationError, match=r"No\.") as failure:
        client.complete([])
    assert type(failure.value) is kind and len(sent()) == before + 1


def test_nothing_at_home_goes_through_a_proxy(chat, monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    client, _ = chat(_message("ok"))

    assert client.complete([]) == "ok"


def test_odd_answers_are_understood(chat):
    client, _ = chat(_message("half", finish_reason="length"))
    with pytest.raises(Truncated):
        client.complete([])
    client, _ = chat((200, {"choices": [{"message": {"refusal": "I can't"}}]}))
    with pytest.raises(Refused, match="can't"):
        client.complete([])
    client, _ = chat((200, {"error": "nope"}))
    with pytest.raises(TranslationError, match="no choices"):
        client.complete([])


def test_thinking_out_loud_is_removed():
    assert strip_reasoning("<think>hmm\n</think>\nHello") == "Hello"
    assert strip_reasoning("hmm</think>Hello") == "Hello"


def test_a_program_that_is_not_running_is_named(server):
    url = server.url
    server.close()

    with pytest.raises(TranslationError, match="check that it is running"):
        ChatClient(f"{url}/v1", "m").complete([])


def test_model_names_are_listed(server):
    server.routes["/v1/models"] = lambda request: request.reply(200, b'{"data": [{"id": "a"}, {"id": "b"}, {}]}')

    assert list_models(f"{server.url}/v1/", "key") == ["a", "b"]
    assert server.requests[0][2]["Authorization"] == "Bearer key"


# -- DeepL -----------------------------------------------------------------


def test_deepl_gets_batches_and_the_scene(monkeypatch):
    sent = []

    def post(url, body, *, headers=None, timeout=None):
        sent.append((url, body, headers))
        return {"translations": [{"text": f"<{text}>"} for text in body["text"]]}

    monkeypatch.setattr(providers.download, "post_json", post)
    provider = DeepLProvider("secret:fx")
    result = provider.translate([f"行{i}" for i in range(45)], languages.get("pt-BR"))

    assert result[44] == "<行44>"
    assert [len(body["text"]) for _, body, _ in sent] == [40, 5]
    url, body, headers = sent[1]
    assert url == "https://api-free.deepl.com/v2/translate"
    assert (body["source_lang"], body["target_lang"]) == ("JA", "PT-BR")
    assert "行39" in body["context"]
    assert headers["Authorization"] == "DeepL-Auth-Key secret:fx"


def _http_error(code, body=b"{}"):
    return urllib.error.HTTPError("https://api.deepl.com", code, "x", {}, io.BytesIO(body))


def test_deepl_plans_without_instructions_still_work(monkeypatch):
    sent = []

    def post(url, body, **_):
        sent.append(dict(body))
        if "custom_instructions" in body:
            raise _http_error(400)
        return {"translations": [{"text": "ok"}]}

    monkeypatch.setattr(providers.download, "post_json", post)

    assert DeepLProvider("k").translate(["行"], EN) == ["ok"]
    assert "custom_instructions" not in sent[-1]


def test_deepl_says_what_is_wrong(monkeypatch):
    with pytest.raises(TranslationError, match="key is required"):
        DeepLProvider("").translate(["行"], EN)
    assert DeepLProvider("k").translate(["", " "], EN) == ["", ""]

    def quota(*_args, **_kw):
        raise _http_error(456)

    monkeypatch.setattr(providers.download, "post_json", quota)
    with pytest.raises(TranslationError, match="DeepL"):
        DeepLProvider("k").translate(["行"], EN)


def test_a_short_loss_of_the_connection_is_waited_out(monkeypatch):
    monkeypatch.setattr(providers, "pause", lambda seconds, is_cancelled: None)
    troubles = [urllib.error.URLError("gone"), ConnectionResetError(), TimeoutError()]

    def post(*_args, **_kw):
        if troubles:
            raise troubles.pop()
        return {"translations": [{"text": "ok"}]}

    monkeypatch.setattr(providers.download, "post_json", post)
    assert DeepLProvider("k").translate(["行"], EN) == ["ok"]
    troubles += [urllib.error.URLError("gone")] * 4
    with pytest.raises(TranslationError, match="Could not reach the server"):
        DeepLProvider("k").translate(["行"], EN)


# -- the translator on this computer ---------------------------------------


class FakeServer:
    base_url, key, device, running = "http://127.0.0.1:1/v1", "k", "the CPU", True

    def stop(self):
        self.running = False


def _local(monkeypatch, answer, **options):
    client = FakeChat(answer)
    monkeypatch.setattr(providers, "ChatClient", lambda *a, **k: client)
    provider = LocalProvider("server", "model", **options)
    provider._server = FakeServer()
    return provider, client


def test_the_light_model_gets_one_line_at_a_time_with_its_past(monkeypatch):
    provider, client = _local(monkeypatch, lambda _body, content: "OK" if "二" in content.rsplit("\n", 1)[-1] else "First")
    context = Context(glossary=(("一", "Ichi"),))

    assert provider.translate(["一", "二"], EN, context=context) == ["First", "OK"]
    assert "一 translates to Ichi" in client.requests[0]
    assert "一 → First" in client.requests[1]
    assert client.requests[1].endswith("[Source Text]\n二")


def test_an_unusable_line_is_tried_again_without_its_past(monkeypatch):
    provider, client = _local(monkeypatch, lambda _body, content: "ひらがなのまま" if "Background" in content else "Plain")
    context = Context(before=(("前", "Before"),))

    assert provider.translate(["二"], EN, context=context) == ["Plain"]
    assert len(client.requests) == 2


def test_a_crash_in_the_middle_costs_a_restart_and_not_the_file(monkeypatch):
    provider, _ = _local(monkeypatch, lambda _body, _content: "")
    ways = ["without checkpoints", "CPU"]

    def answer(_body, _content):
        if ways:  # the driver takes the server down with it
            provider._server.running = False
            raise TranslationError("No answer")
        return "OK"

    def restart(_is_cancelled):
        provider._server.running = bool(ways and ways.pop(0))
        return provider._server.running

    monkeypatch.setattr(providers, "ChatClient", lambda *a, **k: FakeChat(answer))
    provider._server.restart = restart
    assert provider.translate(["一", "二"], EN) == ["OK", "OK"]

    provider._server.running, ways[:] = False, []
    provider._server.start = lambda _is_cancelled: ways.append("dies again")
    with pytest.raises(TranslationError, match="No answer"):
        provider._server.restart = lambda _is_cancelled: False
        provider.translate(["一"], EN)


def test_the_large_model_reads_the_whole_scene(monkeypatch):
    provider, client = _local(monkeypatch, lambda body, _system: "Alone" if body is None else json.dumps({"lines": [{"id": 1, "text": "One"}, {"id": 3, "text": "Three"}]}), scene=12)

    assert provider.translate(["一", "二", "三"], EN) == ["One", "Alone", "Three"]
    assert len(client.requests) == 2


# -- which translators are there -------------------------------------------


def _config(**fields) -> AppConfig:
    cfg = AppConfig()
    for name, value in fields.items():
        setattr(cfg.translation, name, value)
    return cfg


def test_a_service_without_its_key_is_not_ready():
    # Version 2 called it ready and failed after the transcription.
    engines = {item.key: item for item in available_engines(_config())}
    assert set(engines) == {LOCAL, OPENAI, DEEPL}
    assert not any(item.ready for item in engines.values())
    assert "key" in engines[OPENAI].reason

    keystore.put("openai", "sk-1")
    keystore.put("deepl", "k")
    engines = {item.key: item for item in available_engines(_config())}
    assert engines[OPENAI].ready and engines[DEEPL].ready


def test_a_program_on_this_computer_needs_a_model_but_no_key():
    engines = {item.key: item for item in available_engines(_config(preset="ollama"))}
    assert "Choose a model" in engines[OPENAI].reason
    engines = {item.key: item for item in available_engines(_config(preset="ollama", model="gemma"))}
    assert engines[OPENAI].ready


def test_the_local_translator_needs_engine_and_model(manager, install, windows):
    assert "engine" in available_engines(_config())[0].reason
    install("engine:ggml")
    assert "AI translator" in available_engines(_config())[0].reason
    install("translate:hy-mt3-1.8b")
    assert available_engines(_config())[0].ready

    provider = build_provider(LOCAL, _config())
    assert isinstance(provider, LocalProvider) and provider.scene == 1
    install("translate:hy-mt3-7b")
    assert build_provider(LOCAL, _config(local_model="translate:hy-mt3-7b")).scene == 12


def test_where_there_is_no_engine_the_way_out_is_named(monkeypatch):
    monkeypatch.setattr(engine.catalog, "can_run", lambda kind: False)
    [local] = [item for item in available_engines() if item.key == LOCAL]

    assert not local.ready and "Ollama" in local.reason


def test_a_service_is_built_from_its_preset():
    keystore.put("openai", "sk-1")
    provider = build_provider(OPENAI, _config())

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.endpoint == "https://api.openai.com/v1/chat/completions"
    assert provider.client.model == presets.get("openai").model
    assert provider.client.api_key == "sk-1"

    provider = build_provider(OPENAI, _config(preset="custom", base_url="http://localhost:9/v1/", model="x"))
    assert provider.endpoint == "http://localhost:9/v1/chat/completions"


def test_what_cannot_be_built_is_explained():
    with pytest.raises(TranslationError, match="not installed"):
        build_provider(LOCAL, _config())
    with pytest.raises(TranslationError, match="NLLB translator is not installed"):
        build_provider(OFFLINE, _config())
    with pytest.raises(TranslationError, match="Unknown translation engine"):
        build_provider("babelfish", _config())


def test_the_settings_test_translates_one_line(monkeypatch):
    provider = Echo()
    monkeypatch.setattr(engine, "build_provider", lambda *a, **k: provider)
    save_config(AppConfig())

    assert engine.try_out(DEEPL, _config(target_languages=["pt-BR"])).startswith("pt-BR:")
    assert provider.closed == 1


@pytest.mark.parametrize("preset", presets.PRESETS, ids=lambda item: item.key)
def test_presets_make_sense(preset):
    assert presets.for_url(preset.base_url).key == preset.key
    assert preset.needs_key == (not preset.is_local and preset.key != presets.CUSTOM)
    assert bool(preset.model) == preset.needs_key
    assert preset.base_url == "" or preset.base_url.startswith(("https://", "http://localhost"))
