# tests/test_log_hygiene_button.py
"""Log hygiene for ``button.py``: no credential wording before a placeholder.

The Semgrep rule ``python-logger-credential-disclosure`` reads the format
string alone, so a message that names the kind of renewal next to a ``%s`` is
reported although it logs no secret. The check walks every logger call in the
module, so a reworded message cannot slip back. It reads literal format strings
only; what the arguments carry is not covered here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from custom_components.googlefindmy import button

# Format-string regex of the Semgrep rule, applied here to the whole literal
# (stricter than Semgrep, which only looks at its first source line).
_CREDENTIAL_WORDING = re.compile(
    r"(?i).*(api.key|secret|credential|token|password).*%s.*"
)


def _format_strings() -> list[tuple[int, str]]:
    """Return line and literal format string of every logger call."""

    tree = ast.parse(Path(button.__file__).read_text(encoding="utf-8"))
    return [
        (node.lineno, node.args[0].value.replace("\n", " "))
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "_LOGGER"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ]


def test_module_has_logger_calls() -> None:
    """The check below must not pass because it found nothing to read."""

    assert len(_format_strings()) >= 10


def test_no_credential_wording_before_placeholder() -> None:
    """No format string puts a credential word in front of a placeholder."""

    offenders = [
        (line, text)
        for line, text in _format_strings()
        if _CREDENTIAL_WORDING.match(text)
    ]
    assert offenders == []
