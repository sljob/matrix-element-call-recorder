"""rc8: файл ответов не должен ругаться на собственные ключи.

В rc7 установка писала "ключи вне схемы (приняты как есть)" для ключей,
которые читает сам же инсталлятор. Выглядело это как поломанный файл ответов,
и оператор шёл править рабочий конфиг. Тест сравнивает схему с тем, что
реально читает код, и падает при любом новом таком расхождении.
"""

import glob
import importlib.util
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INSTALLER = os.path.join(ROOT, "installer")


def load_answers():
    spec = importlib.util.spec_from_file_location(
        "answers_under_test", os.path.join(INSTALLER, "answers.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def keys_read_by_code():
    used = set()
    for path in glob.glob(os.path.join(INSTALLER, "*.py")):
        text = open(path, encoding="utf-8").read()
        used |= set(re.findall(r'\ba\.(?:s|b|i|raw|as_path)\(\s*"([A-Z][A-Z0-9_]+)"', text))
    return used


def test_every_key_read_by_code_is_declared():
    module = load_answers()
    missing = sorted(keys_read_by_code() - set(module.SCHEMA))
    assert missing == [], "ключи читаются кодом, но не объявлены в SCHEMA: %s" % missing


def test_spki_and_ca_are_declared():
    module = load_answers()
    for key in ("CHROMIUM_SPKI_HASH", "TLS_CA_FILE",
                "ELEMENT_MODULES_HOST_DIR", "ELEMENT_MODULE_PERSIST"):
        assert key in module.SCHEMA, key


def test_unknown_key_is_a_note_not_an_error(tmp_path):
    """Неизвестный ключ не должен валить установку: он остаётся доступен."""
    module = load_answers()
    path = tmp_path / "answers.env"
    path.write_text("DOMAIN=example.org\nSOME_FUTURE_KEY=42\n", encoding="utf-8")
    parsed = module.Answers.load(str(path))
    assert parsed.s("SOME_FUTURE_KEY") == "42"
    assert any("вне схемы" in note for note in parsed.notes)
