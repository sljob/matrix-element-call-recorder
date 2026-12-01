import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "installer"))
sys.path.insert(0, ROOT)

import answers  # noqa: E402
import images  # noqa: E402
import module_loader as element  # noqa: E402,F401
import nginxconf  # noqa: E402
import plan as plan_mod  # noqa: E402
import shell  # noqa: E402

DOMAIN = "meet.example.org"


@pytest.fixture
def write_answers(tmp_path):
    def write(text):
        path = tmp_path / "answers.env"
        path.write_text(text, encoding="utf-8")
        return str(path)
    return write


@pytest.fixture
def minimal(write_answers, tmp_path):
    """Ответы, которых достаточно без docker: gateway, автоопределение."""
    return answers.Answers.load(write_answers(
        'DOMAIN="%s"\nPLUGIN_DIR="%s"\nIMAGE_SOURCE="local"\n'
        % (DOMAIN, tmp_path / "plugin")
    ))


class FakeDocker:
    """Подмена shell-функций docker. Никакого демона в тестах."""

    def __init__(self, containers=None, networks=None, images=None, ports=None):
        self.containers = containers or {}
        self.networks = networks or {}
        self.images = images or {}
        self.ports = ports or {}

    def inspect(self, name):
        entry = self.containers.get(name)
        if not entry:
            return None
        data = {"Name": name, "Config": {"Image": entry.get("image", ""), "Env": entry.get("env", []),
                                         "ExposedPorts": entry.get("exposed", {})},
                "Mounts": entry.get("mounts", []),
                "NetworkSettings": {"Networks": {n: {"IPAddress": ip}
                                                 for n, ip in (entry.get("nets") or {}).items()},
                                    "Ports": self.ports.get(name, {})},
                "State": {"Running": True, "Status": "running"}}
        return data

    def installed(self, monkeypatch):
        monkeypatch.setattr(shell, "inspect", self.inspect)
        monkeypatch.setattr(shell, "running_containers", lambda: list(self.containers))
        monkeypatch.setattr(shell, "all_containers", lambda: list(self.containers))
        monkeypatch.setattr(shell, "container_env",
                            lambda name: dict(v.split("=", 1) for v in
                                              (self.containers.get(name, {}).get("env") or [])
                                              if "=" in v))
        monkeypatch.setattr(shell, "container_networks",
                            lambda name: sorted((self.containers.get(name, {}).get("nets") or {})))
        monkeypatch.setattr(shell, "container_ip",
                            lambda name, network="": (self.containers.get(name, {}).get("nets") or {}).get(network, ""))
        monkeypatch.setattr(shell, "network_exists", lambda name: name in self.networks)
        monkeypatch.setattr(shell, "network_gateway", lambda name: self.networks.get(name, ""))
        monkeypatch.setattr(shell, "image_exists", lambda ref: ref in self.images)
        monkeypatch.setattr(shell, "image_id", lambda ref: self.images.get(ref, ""))
        monkeypatch.setattr(shell, "images_matching",
                            lambda repo: [r for r in self.images if r.rsplit(":", 1)[0] == repo])
        monkeypatch.setattr(shell, "published_port",
                            lambda name, key="80/tcp": (self.ports.get(name, {}).get(key) or
                                                        [{}])[0].get("HostPort", ""))
        monkeypatch.setattr(shell, "port_free", lambda port: True)
        monkeypatch.setattr(shell, "port_owner", lambda port: "")
        return self


@pytest.fixture
def stack_fake(monkeypatch):
    return FakeDocker(
        containers={
            "element": {"image": "vectorim/element-web:latest", "nets": {"matrix-addons": "172.21.0.10"},
                        "mounts": [{"Type": "bind", "Destination": "/app",
                                    "Source": "/srv/element"}]},
            "synapse": {"image": "matrixdotorg/synapse:latest", "nets": {"matrix-addons": "172.21.0.5"}},
            "element-call": {"image": "ghcr.io/element-hq/element-call:latest",
                             "nets": {"matrix-addons": "172.21.0.11"}},
            "livekit": {"image": "livekit/livekit-server:latest", "nets": {"matrix-addons": "172.21.0.6"}},
        },
        networks={"matrix-addons": "172.21.0.1"},
        images={
            "nginx:1.27-alpine": "sha256:" + "a" * 64,
            "recorder-plugin/controller:3.4.0": "sha256:" + "b" * 64,
            "recorder-plugin/portal:3.4.0": "sha256:" + "c" * 64,
            "recorder-plugin/publisher:3.4.0": "sha256:" + "d" * 64,
            "recorder-plugin/recorder:3.4.0": "sha256:" + "e" * 64,
        },
        ports={"element": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18080"}]},
               "synapse": {"8008/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18008"}]},
               "element-call": {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8090"}]},
               "livekit": {"7880/tcp": [{"HostIp": "127.0.0.1", "HostPort": "17880"}]}},
    ).installed(monkeypatch)
