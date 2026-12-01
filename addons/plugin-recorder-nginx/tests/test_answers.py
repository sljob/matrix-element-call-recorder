"""Файл ответов: реальные отказы прошлых версий как тесты."""

import os

import pytest

import answers
from answers import Answers, AnswersError


def test_inline_comment_after_quoted_value(write_answers):
    """Строка 2 журнала: NGINX_MODE="standalone"   # комментарий."""
    a = Answers.load(write_answers(
        'NGINX_MODE="standalone"                # standalone nginx (http) на локальном порту\n'
        'STANDALONE_PORT="18085"   # порт шлюза\n'))
    assert a["NGINX_MODE"] == "standalone"
    assert a["STANDALONE_PORT"] == "18085"


def test_unquoted_value_with_comment(write_answers):
    a = Answers.load(write_answers("DOMAIN=meet.example.org   # основной домен\n"))
    assert a["DOMAIN"] == "meet.example.org"


def test_hash_inside_unquoted_value_is_kept(write_answers):
    a = Answers.load(write_answers('SPKI="abc#def"\nTOKENISH=abc#def\n'))
    assert a["SPKI"] == "abc#def"
    assert a["TOKENISH"] == "abc#def"


def test_variable_expansion_from_earlier_keys(write_answers):
    """${CONTROLLER_HOST}:${CONTROLLER_PORT} из answers.full прошлой версии."""
    a = Answers.load(write_answers(
        "CONTROLLER_HOST=127.0.0.1\nCONTROLLER_PORT=8765\n"
        "CONTROLLER_URL=http://${CONTROLLER_HOST}:${CONTROLLER_PORT}\n"
        "RECORDER_URL=http://$CONTROLLER_HOST:8788\n"))
    assert a["CONTROLLER_URL"] == "http://127.0.0.1:8765"
    assert a["RECORDER_URL"] == "http://127.0.0.1:8788"


def test_unknown_variable_is_left_alone(write_answers):
    a = Answers.load(write_answers("X=${NOT_DEFINED}/path\n"))
    assert a["X"] == "${NOT_DEFINED}/path"


def test_log_line_in_answers_is_named_with_lineno(write_answers):
    """В файл ответов попадал вывод docker pull."""
    path = write_answers(
        "DOMAIN=meet.example.org\n"
        "[1;33mWARN[0m: Не удалось вытянуть ghcr.io/sljob/rec-portal:3.3.0\n"
        "LIB=/tmp\n")
    with pytest.raises(AnswersError) as info:
        Answers.load(path)
    text = str(info.value)
    assert "строка 2" in text
    assert "ghcr.io/sljob/rec-portal" in text
    assert "KEY=VALUE" in text


def test_unclosed_quote_is_reported(write_answers):
    with pytest.raises(AnswersError) as info:
        Answers.load(write_answers('DOMAIN="meet.example.org\n'))
    assert "незакрытая кавычка" in str(info.value)


def test_trailing_junk_after_closing_quote(write_answers):
    with pytest.raises(AnswersError) as info:
        Answers.load(write_answers('DOMAIN="meet.example.org" лишний текст\n'))
    assert "мусор" in str(info.value)


def test_duplicate_key_warns_and_last_wins(write_answers):
    a = Answers.load(write_answers("DOMAIN=a.example.org\nDOMAIN=b.example.org\n"))
    assert a["DOMAIN"] == "b.example.org"
    assert any("дважды" in note for note in a.notes)


def test_export_prefix_and_crlf(write_answers):
    a = Answers.load(write_answers('export DOMAIN="meet.example.org"\r\nPLUGIN_DIR=/opt/x\r\n'))
    assert a["DOMAIN"] == "meet.example.org"
    assert a["PLUGIN_DIR"] == "/opt/x"


def test_old_aliases_are_accepted(write_answers, tmp_path):
    a = Answers.load(write_answers(
        'CUSTOM_CA_PATH="auto"\nRECORDER_HOST_PORT="8788"\nREC_HTTP_PORT="8899"\n'
        'ADDONS_NETWORK_NAME="matrix-addons"\nRECORDER_BOT_USER="@spk:example.org"\n'
        'PLUGIN_DIR="%s"\n' % (tmp_path / "p")))
    assert a["WORKER_PORT"] == "8788"
    assert a["PORTAL_PORT"] == "8899"
    assert a["DOCKER_ADDONS_NETWORK"] == "matrix-addons"
    assert a["RECORDER_BOT_USERS"] == "@spk:example.org"
    assert any("ADDONS_NETWORK_NAME" in note for note in a.notes)


@pytest.mark.parametrize("key", ["RECORDER_BOT_ACCESS_TOKENS", "SYNAPSE_ADMIN_TOKEN_FILE",
                                 "RECORDER_TOKEN"])
def test_tokens_are_refused_with_explanation(write_answers, key):
    a = Answers.load(write_answers('DOMAIN=meet.example.org\n%s="syt_abc"\n' % key))
    with pytest.raises(AnswersError) as info:
        a.passwords()
    assert "только с паролем" in str(info.value)


def test_password_list_and_users(write_answers):
    a = Answers.load(write_answers(
        'DOMAIN="meet.example.org"\nRECORDER_BOT_USERS="recorder, recorder-2"\n'
        'RECORDER_BOT_PASSWORDS="one, two"\n'))
    assert a.passwords() == ["one", "two"]
    assert a.users("meet.example.org") == ["@recorder:meet.example.org",
                                           "@recorder-2:meet.example.org"]


def test_users_autonumbered_from_count(write_answers):
    a = Answers.load(write_answers('DOMAIN="m.example.org"\nRECORDER_BOT_COUNT="2"\n'))
    assert a.users("m.example.org") == ["@recorder-1:m.example.org", "@recorder-2:m.example.org"]


def test_relative_path_is_refused(write_answers):
    with pytest.raises(AnswersError) as info:
        Answers.load(write_answers('PLUGIN_DIR="recorder-plugin"\n'))
    assert "абсолютным путём" in str(info.value)


def test_missing_ca_file_is_refused_early(write_answers):
    with pytest.raises(AnswersError) as info:
        Answers.load(write_answers('TLS_CA_FILE="/nope/site-ca.crt"\n'))
    assert "несуществующий" in str(info.value)


def test_redacted_never_contains_password(write_answers):
    a = Answers.load(write_answers('RECORDER_BOT_PASSWORDS="super-secret"\n'))
    assert "super-secret" not in str(a.redacted())


def test_real_world_answers_file_from_journal(write_answers, tmp_path):
    """Файл, собранный генератором прошлой версии, включая дубли и ${}."""
    text = """ADDONS_NETWORK_NAME=matrix-addons
CHROMIUM_SPKI_HASH=QopjrHOf0X5JILjvH0Yx4NYvsyE1ggq1LWsDAo10g1g=
CONTROLLER_HOST=127.0.0.1
CONTROLLER_PORT=8765
CONTROLLER_URL=http://${CONTROLLER_HOST}:${CONTROLLER_PORT}
CUSTOM_CA_PATH=%s
DOMAIN=meet.example.org
ELEMENT_CALL_URL=http://127.0.0.1:8090
NGINX_MODE=standalone
REC_HTTP_PORT=8899
RECORDER_BOT_USERS=@spk:meet.example.org
RECORDER_HOST_PORT=8788
RECORDER_URL=http://172.18.0.1:8788
RECORDING_API_PREFIX=/recording
STANDALONE_PORT=18085
SYNAPSE_INTERNAL_URL=http://matrix-synapse-1:8008
INSTALL_PROFILE=full
RECORDER_URL=http://172.18.0.1:8788
PLUGIN_DIR=%s
RECORDER_PROFILE_MODE=new
""" % (tmp_path / "site-ca.crt", tmp_path / "plugin")
    (tmp_path / "site-ca.crt").write_text("dummy")
    path = write_answers(text)
    a = Answers.load(path)
    assert a["TLS_CA_FILE"] == str(tmp_path / "site-ca.crt")
    assert a["DOMAIN"] == "meet.example.org"
    assert a["WORKER_PORT"] == "8788"
    assert a["CONTROLLER_URL"] == "http://127.0.0.1:8765"
    assert a["RECORDER_BOT_USERS"] == "@spk:meet.example.org"
    assert any("RECORDER_URL" in note for note in a.notes), "дубль должен быть замечен"
