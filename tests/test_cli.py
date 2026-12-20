"""Tests for CLI flag parsing and how it is written into `config`.

`config` is mutated at startup and every other module reads those attributes at
call time, so a flag that fails to land in `config` silently does nothing.
"""

import pytest

from whisper_paste import app
from whisper_paste import config


_CONFIG_KEYS = (
    "USE_REFINER", "USE_GPU", "USE_CLIPBOARD", "WHISPER_LANGUAGE",
    "WHISPER_MODEL", "HOTKEY", "LOG_DIR", "LOG_TRANSCRIPTS",
    "BEAM_SIZE", "PRELOAD_MODEL", "IDLE_UNLOAD_MINUTES",
)


@pytest.fixture(autouse=True)
def restore_config():
    saved = {key: getattr(config, key) for key in _CONFIG_KEYS}
    yield
    for key, value in saved.items():
        setattr(config, key, value)


def _apply(argv):
    app._apply_args(app._build_parser().parse_args(argv))


def test_defaults_keep_transcripts_out_of_the_log_and_use_the_private_log_dir():
    """A bare command line leaves the built-in defaults in force.

    Since the settings file landed, `_apply_args` reaches these values by *not
    writing them* rather than by writing the flags' defaults — see
    `test_a_bare_parse_does_not_clobber_values_the_settings_file_set`, which
    pins the difference.
    """
    _apply([])

    assert config.LOG_TRANSCRIPTS is False
    assert config.LOG_DIR is None
    assert config.USE_CLIPBOARD is True
    assert config.USE_REFINER is False


def test_a_bare_parse_does_not_clobber_values_the_settings_file_set():
    """The precedence bug this whole flag/None dance exists to prevent.

    `main()` applies whisper-paste.ini and *then* the CLI. When --refine/--type/
    --log-transcripts defaulted to False, `_apply_args` wrote that False over
    whatever the file had just set, so every boolean in the file silently did
    nothing unless the user also passed the matching flag.
    """
    config.USE_REFINER = True
    config.USE_GPU = True
    config.USE_CLIPBOARD = False
    config.LOG_TRANSCRIPTS = True

    _apply([])

    assert config.USE_REFINER is True
    assert config.USE_GPU is True
    assert config.USE_CLIPBOARD is False
    assert config.LOG_TRANSCRIPTS is True


def test_store_true_flags_parse_as_none_when_absent():
    """None, not False: that is the only signal that a flag was not supplied."""
    args = app._build_parser().parse_args([])

    assert args.refine is None
    assert args.gpu is None
    assert args.type is None
    assert args.log_transcripts is None
    assert args.config is None


def test_flags_that_switch_something_off_still_reach_config():
    """--type must be able to beat an ini that asked for clipboard output."""
    config.USE_CLIPBOARD = True

    _apply(["--type"])

    assert config.USE_CLIPBOARD is False


def test_config_flag_carries_the_settings_file_path():
    args = app._build_parser().parse_args(["--config", r"C:\somewhere\x.ini"])

    assert args.config == r"C:\somewhere\x.ini"


def test_log_transcripts_flag_is_opt_in():
    _apply(["--log-transcripts"])

    assert config.LOG_TRANSCRIPTS is True


def test_log_dir_flag_overrides_the_default(tmp_path):
    _apply(["--log-dir", str(tmp_path)])

    assert config.LOG_DIR == str(tmp_path)


def test_existing_flags_still_reach_config():
    _apply(["--refine", "--gpu", "--type", "--lang", "es", "--model", "tiny"])

    assert config.USE_REFINER is True
    assert config.USE_GPU is True
    assert config.USE_CLIPBOARD is False
    assert config.WHISPER_LANGUAGE == "es"
    assert config.WHISPER_MODEL == "tiny"


def test_gpu_flag_still_reaches_config_when_frozen(monkeypatch):
    """Regression pin: the frozen-build rejection must NOT live in _apply_args.

    --gpu is unsupported in the portable build, but the rejection belongs in
    main() (so the user sees a dialog) and in transcriber.py (the authoritative
    check). Moving it here would look tidy and would silently kill the flag for
    everyone running from source.
    """
    monkeypatch.setattr(app.bundle, "is_frozen", lambda: True)

    _apply(["--gpu"])

    assert config.USE_GPU is True


def test_language_and_model_are_left_alone_when_not_passed():
    config.WHISPER_LANGUAGE = "fr"
    config.WHISPER_MODEL = "medium"

    _apply([])

    assert config.WHISPER_LANGUAGE == "fr"
    assert config.WHISPER_MODEL == "medium"


def test_hotkey_flag_lands_in_config():
    """--hotkey COMBO writes to config.HOTKEY."""
    _apply(["--hotkey", "ctrl+alt+d"])

    assert config.HOTKEY == "ctrl+alt+d"


def test_hotkey_is_left_at_default_when_not_passed():
    """A bare parse leaves config.HOTKEY at its built-in default."""
    # Save and reset to the known default first
    config.HOTKEY = config.DEFAULT_HOTKEY

    _apply([])

    assert config.HOTKEY == config.DEFAULT_HOTKEY


# --------------------------------------------------------------------------- #
# Low-resource tuning: --beam-size, --preload/--no-preload, --idle-unload
# --------------------------------------------------------------------------- #
def test_low_resource_defaults_are_unchanged():
    """Opt-in only: a modern laptop must behave exactly as before."""
    assert config.DEFAULT_BEAM_SIZE == 5
    assert config.DEFAULT_IDLE_UNLOAD_MINUTES == 0

    _apply([])

    assert config.BEAM_SIZE == 5
    assert config.PRELOAD_MODEL is True
    assert config.IDLE_UNLOAD_MINUTES == 0


def test_low_resource_flags_parse_as_none_when_absent():
    args = app._build_parser().parse_args([])

    assert args.beam_size is None
    assert args.preload is None
    assert args.idle_unload is None


def test_a_bare_parse_does_not_clobber_low_resource_values_from_the_ini():
    config.BEAM_SIZE = 1
    config.PRELOAD_MODEL = False
    config.IDLE_UNLOAD_MINUTES = 10

    _apply([])

    assert config.BEAM_SIZE == 1
    assert config.PRELOAD_MODEL is False
    assert config.IDLE_UNLOAD_MINUTES == 10


def test_beam_size_flag_lands_in_config():
    _apply(["--beam-size", "1"])

    assert config.BEAM_SIZE == 1


def test_no_preload_flag_lands_in_config():
    _apply(["--no-preload"])

    assert config.PRELOAD_MODEL is False


def test_preload_flag_beats_a_false_value():
    config.PRELOAD_MODEL = False

    _apply(["--preload"])

    assert config.PRELOAD_MODEL is True


@pytest.mark.parametrize("text, expected", [("5", 5), ("0.5", 0.5), ("0", 0)])
def test_idle_unload_flag_lands_in_config(text, expected):
    _apply(["--idle-unload", text])

    assert config.IDLE_UNLOAD_MINUTES == expected


@pytest.mark.parametrize("text", ["0", "-1", "abc", "1.5", ""])
def test_invalid_beam_size_warns_and_falls_back_to_the_default(text):
    """Non-blocking: a bad value must never stop a double-clicked exe."""
    config.BEAM_SIZE = 3
    warnings = []

    app._apply_args(app._build_parser().parse_args(["--beam-size", text]),
                    warnings=warnings)

    assert config.BEAM_SIZE == config.DEFAULT_BEAM_SIZE == 5
    assert len(warnings) == 1
    assert "--beam-size" in warnings[0]


@pytest.mark.parametrize("text", ["-1", "abc", "nan", "inf", "true", ""])
def test_invalid_idle_unload_warns_and_falls_back_to_the_default(text):
    config.IDLE_UNLOAD_MINUTES = 7
    warnings = []

    app._apply_args(app._build_parser().parse_args(["--idle-unload", text]),
                    warnings=warnings)

    assert config.IDLE_UNLOAD_MINUTES == config.DEFAULT_IDLE_UNLOAD_MINUTES == 0
    assert len(warnings) == 1
    assert "--idle-unload" in warnings[0]


def test_invalid_flag_value_without_a_warning_list_is_logged(caplog):
    with caplog.at_level("WARNING", logger="whisper-paste"):
        _apply(["--beam-size", "zero"])

    assert config.BEAM_SIZE == 5
    assert "--beam-size" in caplog.text


@pytest.mark.parametrize("argv, attr, expected", [
    (["--idle-unload", "-inf"], "IDLE_UNLOAD_MINUTES", 0),
    (["--idle-unload", "-nan"], "IDLE_UNLOAD_MINUTES", 0),
    (["--idle-unload", "-1e3"], "IDLE_UNLOAD_MINUTES", 0),
    (["--beam-size", "-1e3"], "BEAM_SIZE", 5),
    (["--beam-size", "-inf"], "BEAM_SIZE", 5),
])
def test_negative_non_digit_flag_values_do_not_exit_or_show_dialog(
    monkeypatch, argv, attr, expected
):
    """H1 regression: argparse must not treat -inf/-nan/-1e3 as unknown options."""
    shown = []
    monkeypatch.setattr(app, "_message_box", lambda text, **kw: shown.append(text))

    # Console mode
    result = app._configure(argv)
    assert getattr(config, attr) == expected
    assert result.error is None
    assert result.warnings
    assert shown == []

    # Windowed mode (sys.stdout / sys.stderr are None)
    monkeypatch.setattr(app.sys, "stdout", None)
    monkeypatch.setattr(app.sys, "stderr", None)
    result = app._configure(argv)
    assert getattr(config, attr) == expected
    assert result.error is None
    assert result.warnings
    assert shown == []


def test_missing_value_followed_by_real_flag_still_fails_argparse():
    """Normalization must not swallow genuine subsequent options like --lang."""
    with pytest.raises(SystemExit) as exc:
        app._parse_args(["--idle-unload", "--lang", "en"])

    assert exc.value.code == 2


def test_idle_unload_above_windows_timeout_max_warns_and_falls_back():
    """M4 regression: values exceeding MAX_IDLE_UNLOAD_MINUTES warn instead of overflowing."""
    warnings = []
    app._apply_args(app._parse_args(["--idle-unload", "72000"]), warnings=warnings)

    assert config.IDLE_UNLOAD_MINUTES == 0
    assert len(warnings) == 1
    assert "--idle-unload" in warnings[0]
