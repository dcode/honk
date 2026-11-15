"""Editor/workspace context providers.

None of these need an editor extension: they read state the editor or git
already leaves on disk. They are best-effort and must never raise into the UI.
"""

from honk.ide.base import EditorSnapshot, OpenEditor
from honk.ide.collect import collect_context, open_in_editor

__all__ = ["EditorSnapshot", "OpenEditor", "collect_context", "open_in_editor"]
