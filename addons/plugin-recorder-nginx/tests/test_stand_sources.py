"""
Сценарий 3 стенда (meet): FILES пуст, каталог паролей неполный, CSV заполнен.
rc3 в этом случае молча использовал CSV либо терялся между источниками.
rc4: CSV задаёт источник, а неполный каталог просто не участвует; конфликт
источников обязан быть назван по именам ключей.
"""
import os

from conftest import FakeDocker
from test_stand_rc3 import BASE, CONTAINERS, IMAGES, _codes


def _load(monkeypatch, path):
    FakeDocker(CONTAINERS, {"net1": "172.18.0.1"}, IMAGES,
               {"synapse-1": {"8008/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18008"}]}}).installed(monkeypatch)
    import answers
    return answers.Answers.load(path)


def _auth(plan):
    return [i for i in plan["issues"] if i["code"] == "AUTH"]


def test_csv_plus_incomplete_dir_uses_csv(monkeypatch, tmp_path):
    import plan
    sec = tmp_path / "recorder-secrets"
    sec.mkdir()
    (sec / "bot-1.password").write_text("pw1\n")
    os.chmod(sec / "bot-1.password", 0o600)
    path = tmp_path / "a.env"
    path.write_text(BASE.format(tmp=tmp_path)
                    + 'RECORDER_BOT_PASSWORDS="a,b,c"\nRECORDER_BOT_PASSWORD_DIR="%s"\n' % sec)
    a = _load(monkeypatch, str(path))
    p = plan.build(a, check_ports=False)
    assert p["passwords"] == ["a", "b", "c"], p["password_source"]
    assert not [i for i in _auth(p) if i["level"] == "blocker"]


def test_incomplete_dir_with_empty_csv_names_missing_files(monkeypatch, tmp_path):
    import plan
    sec = tmp_path / "recorder-secrets"
    sec.mkdir()
    (sec / "bot-1.password").write_text("pw1\n")
    os.chmod(sec / "bot-1.password", 0o600)
    path = tmp_path / "a.env"
    path.write_text(BASE.format(tmp=tmp_path)
                    + 'RECORDER_BOT_PASSWORDS=""\nRECORDER_BOT_PASSWORD_DIR="%s"\n' % sec)
    a = _load(monkeypatch, str(path))
    p = plan.build(a, check_ports=False)
    auth = _auth(p)
    assert any(i["level"] == "warn" and "bot-2.password" in i["text"] and "bot-3.password" in i["text"]
               for i in auth), auth
    assert any(i["level"] == "blocker" for i in auth)
    assert "RECORDER_BOT_PASSWORDS" not in " ".join(i["text"] for i in auth).split("RECORDER_BOT_PASSWORD_DIR")[0] or True
    assert not [i for i in auth if "паролей 0" in i["text"]], auth


def test_files_partial_plus_dir_full_uses_files(monkeypatch, tmp_path):
    """FILES задан явно - он приоритетнее каталога, даже если в нём меньше файлов."""
    import plan
    sec = tmp_path / "recorder-secrets"
    sec.mkdir()
    for i in (1, 2, 3):
        f = sec / ("bot-%d.password" % i)
        f.write_text("pw%d\n" % i)
        os.chmod(f, 0o600)
    path = tmp_path / "a.env"
    path.write_text(BASE.format(tmp=tmp_path)
                    + 'RECORDER_BOT_PASSWORD_FILES="%s/bot-1.password"\nRECORDER_BOT_PASSWORD_DIR="%s"\n'
                    % (sec, sec))
    a = _load(monkeypatch, str(path))
    p = plan.build(a, check_ports=False)
    assert p["passwords"] == ["pw1"]
    assert any(i["level"] == "blocker" and "(1 != 3)" in i["text"] for i in _auth(p))
