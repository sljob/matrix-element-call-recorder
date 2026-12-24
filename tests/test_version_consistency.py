"""Version consistency across the package (rc8)."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_version_file_matches_module_manifests():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    manifest = json.loads((ROOT / "element-module" / "manifest.json").read_text(encoding="utf-8"))
    package = json.loads((ROOT / "element-module" / "package.json").read_text(encoding="utf-8"))
    assert manifest["version"] == version
    assert package["version"] == version


def test_module_source_carries_the_version():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    source = (ROOT / "element-module" / "index.js").read_text(encoding="utf-8")
    assert 'version: "%s"' % version in source


def test_controller_default_version():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    source = (ROOT / "src" / "controller" / "app.py").read_text(encoding="utf-8")
    match = re.search(r'PLUGIN_VERSION = os\.environ\.get\("PLUGIN_VERSION", "([^"]+)"\)', source)
    assert match and match.group(1) == version


def test_installer_reports_the_same_version():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    import subprocess
    import sys
    result = subprocess.run([sys.executable, str(ROOT / "installer" / "install.py"), "--version"],
                            capture_output=True, text=True)
    assert result.returncode == 0
    assert version in result.stdout


def test_no_stale_release_markers_left():
    """The only allowed mention of the plugin release is the provenance line."""
    provenance = "addons/plugin-recorder-nginx 3.4.1-rc8"
    files = ("element-module/index.js", "element-module/manifest.json",
             "element-module/package.json", "src/controller/app.py",
             "src/recorder/server.js", "src/pool/pool-router.py",
             "src/recordings-auth/app.py", "src/portal/recordings_page.py",
             "installer/install.py")
    for rel in files:
        text = (ROOT / rel).read_text(encoding="utf-8").replace(provenance, "")
        assert "3.4.1-rc8" not in text, rel
