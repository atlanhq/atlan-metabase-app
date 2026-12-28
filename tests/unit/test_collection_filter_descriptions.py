"""Regression tests: the collection include/exclude widgets must tell the user
whether a selected collection's sub-collections are covered.

The crawl filter matches collection ids exactly, and the setup screen lists
collections flat, so picking a parent collection says nothing about its
children. The UI description of each widget is the only place a user learns
that rule; these tests pin that the rendered description addresses it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

_UI_CONFIG = Path(__file__).resolve().parents[2] / "app" / "generated" / "metabase.json"
_SUB_COLLECTION = re.compile(
    r"sub[\s-]?collection|child collection|nested collection", re.I
)


def _find_widget(node: Any, key: str) -> dict[str, Any] | None:
    if isinstance(node, dict):
        if key in node and isinstance(node[key], dict) and "ui" in node[key]:
            return node[key]
        for value in node.values():
            found = _find_widget(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find_widget(value, key)
            if found is not None:
                return found
    return None


@pytest.mark.parametrize("widget", ["include-collections", "exclude-collections"])
def test_collection_widget_description_states_sub_collection_rule(widget: str) -> None:
    config = json.loads(_UI_CONFIG.read_text())
    entry = _find_widget(config, widget)
    assert entry is not None, f"{widget} widget missing from the UI config"
    description = entry["ui"].get("description", "")
    assert _SUB_COLLECTION.search(description), (
        f"{widget} description does not say whether sub-collections of a "
        f"selected collection are covered: {description!r}"
    )
