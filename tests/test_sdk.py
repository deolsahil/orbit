"""The published package must be the same code the tests and the sample exercise."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / 'sdk/src/orbit_sdk/__init__.py'
HELPER = ROOT / 'examples/orbit_telemetry.py'


def body(path):
    """Everything after the module docstring."""
    return path.read_text().split('from __future__ import annotations', 1)[1]


def test_sdk_code_is_identical_to_the_example_helper():
    assert body(SDK) == body(HELPER)


def test_sdk_imports_and_exposes_the_documented_api():
    sys.path.insert(0, str(SDK.parents[1]))
    try:
        import orbit_sdk
    finally:
        sys.path.remove(str(SDK.parents[1]))
    for name in ('observe', 'usage', 'operation', 'initialize', 'shutdown'):
        assert callable(getattr(orbit_sdk, name)), name


def test_package_metadata_is_consistent():
    toml = (ROOT / 'sdk/pyproject.toml').read_text()
    assert 'name = "orbit-sdk"' in toml and 'packages = ["src/orbit_sdk"]' in toml
    for dep in ('opentelemetry-api', 'opentelemetry-sdk', 'opentelemetry-exporter-otlp-proto-http'):
        spec = re.search(rf'"{dep}([^"]*)"', toml).group(1)
        assert spec in (ROOT / 'platform/requirements.txt').read_text(), dep   # same version range as the server
    assert (ROOT / 'sdk/LICENSE').read_text() == (ROOT / 'LICENSE').read_text()
    assert 'github.com/' not in (ROOT / 'sdk/README.md').read_text()           # no placeholder links
