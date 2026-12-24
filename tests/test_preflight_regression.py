"""Installer pre-flight regression coverage (live Ubuntu --install findings).

Covers the idempotent re-run improvements and the disk preflight:
  * SOURCE_COMMIT is a soft migration key (updating the published sources
    revision on an existing install must not trip "config fingerprint
    mismatch");
  * during --install, ports already bound by containers of the same
    INSTALL_DIR compose project are not blockers;
  * --check/--install refuse to start below 5 GiB of free disk space.
"""
import types

import pytest

from conftest import load_module


@pytest.fixture()
def install_engine():
    return load_module("install_engine_preflight", "installer/install.py")


# --- fingerprint ------------------------------------------------------------
def test_source_commit_is_a_soft_migration_key(install_engine):
    assert "SOURCE_COMMIT" in install_engine.SOFT_MIGRATION_KEYS


def test_source_commit_update_does_not_change_fingerprint(install_engine):
    base = {"DOMAIN": "example.org", "SOURCE_COMMIT": "a" * 40}
    updated = dict(base, SOURCE_COMMIT="b" * 40)
    assert install_engine.fingerprint(base) == install_engine.fingerprint(updated)


def test_generated_keys_do_not_change_fingerprint(install_engine):
    """Values resolved into 0600 files at install time are not identity."""
    base = {"DOMAIN": "example.org"}
    with_generated = dict(base, LIVEKIT_KEY="x" * 32, LIVEKIT_SECRET="y" * 32,
                          POSTGRES_PASSWORD="z")
    assert install_engine.fingerprint(base) == install_engine.fingerprint(with_generated)


def test_hard_change_still_changes_the_fingerprint(install_engine):
    base = {"DOMAIN": "example.org"}
    assert install_engine.fingerprint(base) != \
        install_engine.fingerprint({"DOMAIN": "other.example.org"})


# --- ports ------------------------------------------------------------------
def socket_factory(busy):
    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def bind(self, addr):
            if addr[1] in busy:
                raise OSError(98, "Address already in use")

    return FakeSocket


def test_check_ports_free_ignores_ports_of_own_project(install_engine, tmp_path,
                                                       monkeypatch):
    """Ports held by this INSTALL_DIR's own containers are not blockers."""
    root = tmp_path / "install"
    monkeypatch.setattr(
        install_engine, "output", lambda cmd:
        "0.0.0.0:443->443/tcp, [::]:443->443/tcp, 0.0.0.0:8788->8788/tcp")
    monkeypatch.setattr(install_engine.socket, "socket", socket_factory({443, 8788}))
    install_engine.check_ports_free(root, [80, 443, 8788, 8448, 5350, 7881])


def test_check_ports_free_fails_on_foreign_busy_port(install_engine, tmp_path,
                                                     monkeypatch):
    root = tmp_path / "install"
    monkeypatch.setattr(install_engine, "output", lambda cmd: "0.0.0.0:5432->5432/tcp")
    monkeypatch.setattr(install_engine.socket, "socket", socket_factory({7881}))
    with pytest.raises(SystemExit) as err:
        install_engine.check_ports_free(root, [7881])
    assert "TCP port is busy: 7881" in str(err.value)


def test_compose_project_ports_survives_docker_failure(install_engine, tmp_path,
                                                       monkeypatch):
    """A missing/broken docker CLI must not abort the preflight."""
    def raising_output(cmd):
        raise install_engine.subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(install_engine, "output", raising_output)
    assert install_engine.compose_project_ports(tmp_path / "install") == set()


def test_compose_project_ports_parses_docker_ps_output(install_engine, tmp_path,
                                                       monkeypatch):
    root = tmp_path / "install"
    monkeypatch.setattr(
        install_engine, "output", lambda cmd:
        "0.0.0.0:443->443/tcp\n0.0.0.0:18008->8008/tcp\n"
        "0.0.0.0:30000-30020->30000-30020/udp\n")
    # Single host ports are collected; host port *ranges* (the LiveKit media
    # relay range) are not needed: they never appear in the wanted list.
    assert install_engine.compose_project_ports(root) == {443, 18008}


# --- disk space -------------------------------------------------------------
def test_check_disk_space_fails_below_5_gib(install_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(install_engine.shutil, "disk_usage",
                        lambda p: types.SimpleNamespace(free=2 * 1024 ** 3))
    with pytest.raises(SystemExit) as err:
        install_engine.check_disk_space(tmp_path / "install")
    message = str(err.value)
    assert "Not enough disk space" in message
    assert "2.0 GiB free" in message and "5.0 GiB" in message


def test_check_disk_space_passes_with_enough_space(install_engine, tmp_path,
                                                   monkeypatch):
    seen = []
    monkeypatch.setattr(install_engine.shutil, "disk_usage",
                        lambda p: seen.append(p) or
                        types.SimpleNamespace(free=50 * 1024 ** 3))
    install_engine.check_disk_space(tmp_path / "install")  # must not raise
    # The not-yet-existing INSTALL_DIR resolves to an existing ancestor.
    assert seen[0] == tmp_path


def test_minimum_is_five_gib(install_engine):
    assert install_engine.MIN_FREE_DISK_BYTES == 5 * 1024 ** 3

