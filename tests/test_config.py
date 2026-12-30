"""Settings: they survive bad files, old files, and half-written ones."""
import sys
import tomllib
from pathlib import Path

import pytest

from jp2subs import config, keystore

#: What version 2.3.0 wrote, keys in plain text included.
OLD = """\
[translation]
enabled = true
provider = "openai"
target_languages = ["en", "pt-BR"]
deepl_api_key = "deepl-secret:fx"
openai_api_key = "sk-secret"
openai_base_url = "{url}"
openai_model = "{model}"
mode = "disabled"

[defaults]
model_size = "large-v3-turbo"
beam_size = 7
mono = false
suppress_tokens = -1
extra_asr_args = {{suppress_blank = false, condition_on_previous_text = "false"}}

[app]
theme = "light"
"""


def _write(text: str) -> Path:
    path = config.default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_roundtrip(tmp_path):
    cfg = config.AppConfig(ffmpeg_path="C:\\tools\\ffmpeg.exe")
    cfg.translation.target_languages = ["en", "es"]
    cfg.translation.glossary = '美咲 = Misaki\n"黒森峰" = Kuromorimine \\ school'
    cfg.app.theme = "light"
    cfg.app.last_update_check = "2026-08-09T12:00:00+00:00"
    cfg.defaults.threads = 12
    cfg.defaults.patience = 1.5
    cfg.defaults.extra_asr_args = {"repetition_penalty": 1.1}

    assert config.load_config(config.save_config(cfg, tmp_path / "config.toml")) == cfg


def test_no_file_means_defaults():
    assert config.load_config() == config.AppConfig()
    assert config.take_notices() == []


# -- files that are not right ----------------------------------------------


@pytest.mark.parametrize("content", [b"this is [not toml", b"\xff\xfe\x00\x93junk", b"[1, 2", b'{"a": '])
def test_a_damaged_file_never_stops_the_app(content):
    path = _write("")
    path.write_bytes(content)

    assert config.load_config() == config.AppConfig()
    assert "damaged" in config.take_notices()[0]
    assert path.with_name("config.broken.toml").read_bytes() == content


def test_values_of_the_wrong_kind_fall_back_one_by_one(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        'version = 3\n[app]\ntheme = "light"\nprefer_gpu = "maybe"\nfrom_the_future = 1\n'
        '[defaults]\nbeam_size = "wide"\npatience = 2\nline_length = 900\nsubtitle_format = "doc"\n',
        encoding="utf-8",
    )
    loaded = config.load_config(path)

    assert loaded.app.theme == "light"
    assert loaded.app.prefer_gpu is True
    assert loaded.defaults.beam_size == 5
    assert loaded.defaults.patience == 2.0
    assert loaded.defaults.line_length == 40
    assert loaded.defaults.subtitle_format == "srt"


def test_a_windows_path_typed_by_hand_is_understood(tmp_path):
    # TOML reads \t as a tab and refuses \m, but people paste paths as they are.
    path = tmp_path / "config.toml"
    path.write_text('version = 3\nffmpeg_path = "C:\\tools\\media\\ffmpeg.exe"\n', encoding="utf-8")

    assert config.load_config(path).ffmpeg_path == "C:\\tools\\media\\ffmpeg.exe"


def test_a_failed_save_leaves_the_old_file(monkeypatch):
    path = config.save_config(config.AppConfig(ffmpeg_path="before"))
    monkeypatch.setattr("tomli_w.dumps", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError, match="disk full"):
        config.save_config(config.AppConfig(ffmpeg_path="after"))
    assert config.load_config().ffmpeg_path == "before"
    assert [item.name for item in path.parent.iterdir()] == ["config.toml"]


# -- coming from version 2 -------------------------------------------------


def test_old_settings_are_carried_over_and_keys_leave_the_file():
    path = _write(OLD.format(url="https://api.openai.com/v1", model="gpt-4o-mini"))
    cfg = config.load_config()

    assert cfg.translation.enabled and cfg.translation.target_languages == ["en", "pt-BR"]
    assert cfg.app.theme == "light"
    assert cfg.defaults.beam_size == 7
    assert cfg.defaults.extra_asr_args == {"condition_on_previous_text": "false"}
    assert cfg.translation.key_for("openai") == "sk-secret"
    assert cfg.translation.key_for("deepl") == "deepl-secret:fx"

    written = path.read_text("utf-8")
    assert "secret" not in written
    assert tomllib.loads(written)["version"] == config.CONFIG_VERSION


def test_a_key_that_cannot_be_stored_is_not_lost(monkeypatch):
    path = config.default_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[translation]\ndeepl_api_key = "secret-1"\nopenai_api_key = "secret-2"\n', encoding="utf-8")
    real = keystore.put

    def put(service, key):
        if service == "openai":
            raise PermissionError(13, "in use")
        real(service, key)

    monkeypatch.setattr(keystore, "put", put)
    config.load_config()

    assert keystore.get("deepl") == "secret-1"
    assert "secret" not in path.read_text("utf-8")
    assert "secret-2" in (path.parent / "config.old.toml").read_text("utf-8")
    assert "config.old.toml" in config.take_notices()[0]


def test_a_model_openai_retires_is_replaced_once():
    _write(OLD.format(url="https://api.openai.com/v1", model="gpt-4o-mini"))
    cfg = config.load_config()

    assert cfg.translation.preset == "openai"
    assert cfg.translation.model == ""  # follows the suggestion from now on
    assert "gpt-4o-mini" in config.take_notices()[0]
    config.load_config()
    assert config.take_notices() == []


@pytest.mark.parametrize(
    ("url", "preset", "base_url"),
    [
        ("https://openrouter.ai/api/v1", "openrouter", ""),
        ("http://localhost:11434/v1", "ollama", ""),
        ("https://llm.example.com/v1/", "custom", "https://llm.example.com/v1"),
    ],
)
def test_an_old_address_finds_its_service(url, preset, base_url):
    _write(OLD.format(url=url, model="my-model"))
    translation = config.load_config().translation

    assert (translation.preset, translation.base_url, translation.model) == (preset, base_url, "my-model")
    assert translation.key_for(preset) == "sk-secret"


def test_the_old_offline_translator_gives_way_when_it_is_gone():
    _write('[translation]\nprovider = "offline"\n')

    assert config.load_config().translation.provider == "local"


# -- ffmpeg ----------------------------------------------------------------


def test_ffmpeg_is_looked_for_in_order(monkeypatch, tmp_path, install):
    program = tmp_path / "ffmpeg.exe"
    program.write_bytes(b"0")
    monkeypatch.setattr(config.shutil, "which", lambda name: "/usr/bin/ffmpeg" if name == "ffmpeg" else None)

    assert config.detect_ffmpeg() == "/usr/bin/ffmpeg"
    managed = install("tool:ffmpeg")
    assert Path(config.detect_ffmpeg()).parent.parent == managed
    assert config.detect_ffmpeg(str(program)) == str(program)
    # A path that no longer exists must not hide a copy that works.
    assert Path(config.detect_ffmpeg("C:/gone/ffmpeg.exe")).parent.parent == managed


def test_the_folder_follows_appdata(monkeypatch):
    monkeypatch.setenv("APPDATA", "/somewhere")

    assert config.app_config_dir() == Path("/somewhere/jp2subs")


# -- keys ------------------------------------------------------------------


def test_keys_come_back_and_can_be_forgotten():
    keystore.put("deepl", "  abc:fx ")

    assert keystore.get("deepl") == "abc:fx"
    assert keystore.get("openai") == ""
    keystore.put("deepl", None)
    assert keystore.get("deepl") == ""
    assert not keystore.path().exists()


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="encryption comes from Windows")
def test_keys_are_not_readable_in_the_file():
    import base64

    keystore.put("deepl", "very-secret-key")
    stored = keystore.path().read_text("utf-8")

    assert "very-secret-key" not in stored
    assert base64.b64encode(b"very-secret-key").decode() not in stored


def test_the_environment_wins_over_a_stored_key(monkeypatch):
    keystore.put("deepl", "stored")
    monkeypatch.setenv("DEEPL_API_KEY", "from-outside")

    assert keystore.get("deepl") == "from-outside"
    assert keystore.is_from_environment("deepl")


def test_a_file_that_is_busy_does_not_cost_the_other_keys(monkeypatch):
    keystore.put("deepl", "one")
    monkeypatch.setattr(keystore.time, "sleep", lambda seconds: None)
    real = Path.read_text

    def busy(path, *args, **options):
        if path == keystore.path():
            raise PermissionError(13, "in use")
        return real(path, *args, **options)

    monkeypatch.setattr(Path, "read_text", busy)
    with pytest.raises(PermissionError):
        keystore.put("openai", "two")
    assert keystore.get("deepl") == ""  # reading may go on without
    monkeypatch.setattr(Path, "read_text", real)
    assert keystore.get("deepl") == "one"


def test_a_key_that_cannot_be_decrypted_counts_as_missing():
    keystore.put("deepl", "abc")
    keystore.path().write_text('{"deepl": "dpapi:AAAA", "openai": "nonsense"}', encoding="utf-8")

    assert keystore.get("deepl") == ""
    assert keystore.get("openai") == ""
