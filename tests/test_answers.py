"""Answers file parsing and schema (rc8 regression coverage)."""
import pytest

import answers as answers_mod


def write(tmp_path, text):
    path = tmp_path / "answers.conf"
    path.write_text(text, encoding="utf-8")
    return path


def test_inline_comment_is_stripped(tmp_path):
    values, _warnings = answers_mod.parse_file(
        write(tmp_path, 'NGINX_MODE="standalone"      # comment\n'))
    assert values["NGINX_MODE"] == "standalone"


def test_variable_expansion_from_earlier_lines(tmp_path):
    values, _warnings = answers_mod.parse_file(write(tmp_path, (
        "DOMAIN=meet.example.org\n"
        "HOSTNAME=${DOMAIN}\n"
        "URL=https://$DOMAIN/x\n")))
    assert values["HOSTNAME"] == "meet.example.org"
    assert values["URL"] == "https://meet.example.org/x"


def test_junk_line_stops_parsing_with_line_number(tmp_path):
    path = write(tmp_path, "DOMAIN=a.example.org\nsha256:abc Cannot pull manifest\n")
    with pytest.raises(answers_mod.AnswersError) as err:
        answers_mod.parse_file(path)
    assert "line 2" in str(err.value)


def test_duplicate_key_is_a_warning_not_an_error(tmp_path):
    values, warnings = answers_mod.parse_file(
        write(tmp_path, "DOMAIN=a.example.org\nDOMAIN=b.example.org\n"))
    assert values["DOMAIN"] == "b.example.org"
    assert warnings and "set twice" in warnings[0]


def test_legacy_alias_is_applied(tmp_path):
    path = tmp_path / "answers.conf"
    path.write_text("RECORDER_BOT_USER=rec\n", encoding="utf-8")
    a = answers_mod.Answers.load(path)
    assert a.raw("RECORDER_BOT_USERS") == "rec"
    assert any("legacy name" in note for note in a.notes)


def test_typed_getters():
    a = answers_mod.Answers({"N": "4", "FLAG": "true", "EMPTY": '""'})
    assert a.i("N", 2) == 4
    assert a.b("FLAG") is True
    assert a.raw("EMPTY") == ""
    a["N"] = "not-a-number"
    with pytest.raises(answers_mod.AnswersError):
        a.i("N", 2)


def test_password_token_sources_are_rejected():
    a = answers_mod.Answers({"RECORDER_BOT_ACCESS_TOKENS": "syt_x"})
    with pytest.raises(answers_mod.AnswersError):
        a.passwords()


def test_single_password_source_rule(tmp_path):
    a = answers_mod.Answers({
        "RECORDER_BOT_PASSWORDS": "a,b",
        "RECORDER_BOT_PASSWORDS_JSON": '["a","b"]',
    })
    with pytest.raises(answers_mod.AnswersError):
        a.passwords()


def test_csv_password_count_must_match_accounts():
    a = answers_mod.Answers({"RECORDER_BOT_PASSWORDS": "a,b", "RECORDER_BOT_USERS": "u1,u2,u3"})
    with pytest.raises(answers_mod.AnswersError):
        a.passwords()


def test_users_are_normalized_to_mxids():
    a = answers_mod.Answers({"RECORDER_BOT_USERS": "rec, @full:other.org"})
    assert a.users("example.org") == ["@rec:example.org", "@full:other.org"]


def test_redacted_hides_secrets():
    a = answers_mod.Answers({"ADMIN_PASSWORD": "top", "DOMAIN": "x.org"})
    red = a.redacted()
    assert red["ADMIN_PASSWORD"] == "***"
    assert red["DOMAIN"] == "x.org"


# --- strict schema validation (live --install finding) ----------------------

def test_unknown_key_is_a_hard_error_listing_allowed_keys():
    a = answers_mod.Answers({"ADMIN_USERZ": "admin"})
    with pytest.raises(answers_mod.AnswersError) as err:
        a.check()
    message = str(err.value)
    assert "ADMIN_USERZ" in message
    assert "ADMIN_USER" in message       # allowed keys are listed
    assert "answers.example" in message


def test_optional_addon_key_stays_allowed():
    answers_mod.Answers({"STAFF_DIRECTORY_ENABLED": "false"}).check()


def test_every_schema_default_is_in_the_schema():
    for key in answers_mod.DEFAULTS:
        assert key in answers_mod.SCHEMA, key


def test_answers_example_itself_passes_strict_validation(tmp_path, monkeypatch):
    """Documentation drift guard: keys shown in answers.example must be known."""
    import os
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(root)
    a = answers_mod.Answers.load(root / "answers.example")
    a.check()  # must not raise
    unknown = [k for k in a if k not in answers_mod.SCHEMA]
    assert unknown == []
