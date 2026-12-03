"""rc8: одна версия во всех файлах релиза (в rc7 в коде оставались rc3/rc6)."""
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


VERSION = read("VERSION").strip()


def test_manifests_match_version():
    assert json.loads(read("manifest.json"))["version"] == VERSION
    assert json.loads(read("package.json"))["version"] == VERSION


def test_code_defaults_match_version():
    assert '"PLUGIN_VERSION", "%s"' % VERSION in read("src/controller/app.py")
    assert 'version: "%s"' % VERSION in read("index.js")


def test_answers_example_header_matches_version():
    assert VERSION in read("answers.example").splitlines()[1]


def test_docs_name_the_right_archive():
    for rel in ("README.md", "README.ru.md", "START-HERE.ru.md"):
        names = set(re.findall(r"plugin-recorder-nginx-(3\.4\.1-rc\d+)", read(rel)))
        assert names <= {VERSION}, (rel, names)


def test_files_promised_by_docs_are_in_the_kit():
    # rc8-кандидат обещал в START-HERE готовый answers.meet.env, которого не было в архиве
    for rel in ("answers.example", "install.sh", "CHANGELOG.ru.md"):
        assert os.path.isfile(os.path.join(ROOT, rel)), rel


def test_answer_files_carry_current_version_and_no_unknown_keys():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "answers_vc", os.path.join(ROOT, "installer", "answers.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for rel in [r for r in ("answers.meet.env", "answers.example") if os.path.isfile(os.path.join(ROOT, r))]:
        text = read(rel)
        assert set(re.findall(r"3\.4\.1-rc\d+", text)) <= {VERSION}, rel
        loaded = module.Answers.load(os.path.join(ROOT, rel))
        assert not [n for n in loaded.notes if "вне схемы" in n], (rel, loaded.notes)
        assert sorted(set(loaded) - set(module.SCHEMA)) == [], rel


def test_installer_stages_sources_into_release_dir_of_this_version():
    # rc7: рантайм читал releases/3.4.1-rc6/controller/app.py - исправление туда не попало
    assert 'PLUGIN_VERSION = "%s"' % VERSION in read("installer/plan.py")
    stack = read("installer/stack.py")
    assert '"releases", plan["version"]' in stack
    for rel in ("controller/app.py", "portal/index.py", "portal/recordings_page.py"):
        assert '"%s"' % rel in stack, rel
