"""Fix 2: no duplicate recorder toolbars in the Element Web room header.

Live finding on Element Web 1.12.23: two identical toolbars
(Recordings | Record | Stop | Ready) rendered side by side and polled
/api/record/status twice. The module must therefore

  * register its room-header callback exactly once (module-level singleton
    flag), because a duplicate "modules" entry instantiates the module twice;
  * keep at most one wrapper DOM node per room ("deduplicate active DOM
    nodes", unique container id), and
  * never refuse to render a room it has seen before: the earlier
    _ROOM_MOUNTED registry hid the recorder button permanently after
    switching rooms and coming back.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_JS = ROOT / "element-module" / "index.js"
HAS_NODE = shutil.which("node") is not None


def test_singleton_flag_guards_the_header_callback_registration():
    src = MODULE_JS.read_text(encoding="utf-8")
    assert "let _INSTANCE_CREATED = false;" in src
    guard = src.index("if (_INSTANCE_CREATED)")
    set_flag = src.index("_INSTANCE_CREATED = true")
    register = src.index("addRoomHeaderButtonCallback((roomId)")
    assert guard < set_flag < register, \
        "load() must check the singleton, set it before the first await, and " \
        "only then register the room-header callback"


def test_no_room_history_gate_can_hide_the_button():
    src = MODULE_JS.read_text(encoding="utf-8")
    assert "_ROOM_MOUNTED" not in src, \
        "a room-history registry gated the render; switching rooms and coming " \
        "back permanently hid the recorder button"
    body = re.search(r"renderHeaderButtons\(roomId\) \{.*?\n  \}", src, re.S)
    assert body, "renderHeaderButtons must stay a method of RecorderModule"
    assert "has(roomId)" not in body.group(0), \
        "renderHeaderButtons may only bail out on no-room/guest/call checks, " \
        "never on room history"


def test_wrapper_has_a_unique_dom_id_and_dedup_runs_after_mount():
    src = MODULE_JS.read_text(encoding="utf-8")
    assert re.search(r'const WRAP_DOM_ID = "[^"]+"', src)
    assert "id: WRAP_DOM_ID" in src, "the wrapper div needs its unique DOM id"
    assert "function dedupeWrappers(roomId, keep)" in src
    assert "ref: wrapRef" in src, "dedup must keep the freshly mounted wrapper"
    effect = re.search(r"if \(wrapRef && typeof React\.useEffect === \"function\"\) \{\s*"
                       r"React\.useEffect\(\(\) => \{\s*"
                       r"dedupeWrappers\(store\.roomId, wrapRef\.current\)",
                       src)
    assert effect, "deduplication must run as a post-mount effect on our own ref"


@pytest.mark.skipif(not HAS_NODE, reason="Node.js is not installed")
def test_double_init_registers_once_and_reentry_still_renders(tmp_path):
    """Two module instances (a duplicate "modules" entry in config.json) may
    not produce two toolbars, and re-entering a room must render the button
    again instead of hiding it forever."""
    harness = tmp_path / "harness.mjs"
    harness.write_text(
        "globalThis.window = {\n"
        "  location: { origin: 'https://example.org' },\n"
        "  React: { createElement: (type, props, ...children) => "
        "({ type, props, children }),\n"
        "           useRef: () => ({ current: null }),\n"
        "           useEffect: () => {} },\n"
        "};\n"
        "globalThis.document = {\n"
        "  documentElement: { lang: 'en' },\n"
        "  getElementById: () => null,\n"
        "  createElement: () => ({}),\n"
        "  head: { appendChild: () => {} },\n"
        "  querySelectorAll: () => [],\n"
        "};\n"
        "globalThis.navigator = { language: 'en' };\n"
        "const registered = [];\n"
        "const api = { config: { get: () => ({}) }, i18n: { language: 'en' },\n"
        "              profile: {},\n"
        "              extras: { addRoomHeaderButtonCallback: "
        "(cb) => registered.push(cb) } };\n"
        "const mod = await import(" + json.dumps(MODULE_JS.as_uri()) + ");\n"
        "const first = new mod.default(api);\n"
        "await first.load();\n"
        "const second = new mod.default(api);\n"
        "await second.load();\n"
        "console.log('REGISTERED=' + registered.length);\n"
        "const cb = registered[0];\n"
        "console.log('REENTER=' + Boolean(cb('!a:example.org') "
        "&& cb('!b:example.org') && cb('!a:example.org')));\n",
        encoding="utf-8")
    result = subprocess.run(["node", str(harness)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "REGISTERED=1" in result.stdout, \
        "a duplicate module instance must not register a second toolbar"
    assert "REENTER=true" in result.stdout, \
        "re-entering a room must render the recorder button again"
