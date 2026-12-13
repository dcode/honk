"""Escaping for values honk interpolates into its own framed prompt text (#9, VULN-09).

honk wraps some context it sends the agent in XML-like tags, e.g. ``<editor-context>``.
The wording and tags are honk's own; the values inside them (file paths, the context
source) come from the workspace or the editor and can contain anything a filename can.
:func:`escape_framed` makes such a value inert: it can't end the block, start a new
tag, or forge a new line of context.
"""

from __future__ import annotations

import html
import re

# C0 controls (including \t, \r and \n), DEL, C1 controls (including NEL, \x85) and the
# Unicode line/paragraph separators: everything str.splitlines() or a terminal treats
# as a line break or control sequence.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def escape_framed(value: str) -> str:
    """*value* with control characters removed and ``< > & " '`` HTML-escaped."""
    return html.escape(_CONTROL.sub("", value), quote=True)
