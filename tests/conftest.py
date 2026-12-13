"""Set-up shared by the test files.

The pure tests need nothing but pytest. The glue tests
(``test_maintenance_glue.py``) need ``pytest-homeassistant-custom-component``,
and skip without it. Where it is installed, its plugin wants
pytest-asyncio's auto mode (else every plain test errors on its autouse
async fixture) and the repository's ``custom_components`` imported first:
Home Assistant's loader imports ``custom_components`` from its test config
directory otherwise, and that package has no ``gramtrack``. Without the
plugin this file changes nothing.
"""

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]


def pytest_configure(config):
    if not config.pluginmanager.hasplugin("homeassistant"):
        return
    config.option.asyncio_mode = "auto"
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import custom_components  # noqa: F401  (the repository's, a namespace package)
