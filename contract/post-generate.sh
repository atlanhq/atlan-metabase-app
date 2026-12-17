#!/bin/sh
# Toolkit 1.2.0 still generates an orjson validator. Remove this bridge once
# the pinned toolkit emits msgspec natively (application-sdk#5717).
set -eu
python3 - <<'PY'
from pathlib import Path

path = Path("app/generated/_input.py")
source = path.read_text(encoding="utf-8")
if "orjson" in source:
    replacements = {
        "import orjson\n": "import msgspec\n",
        "parsed = orjson.loads(stripped)": "parsed = msgspec.json.decode(stripped)",
        "except orjson.JSONDecodeError:": "except msgspec.DecodeError:",
    }
    for old, new in replacements.items():
        if source.count(old) != 1:
            raise SystemExit("Unexpected generated JSON validator. Check the toolkit pin.")
        source = source.replace(old, new)
    if "orjson" in source:
        raise SystemExit("Unrecognized orjson usage in generated input")
    compile(source, str(path), "exec")
    path.write_text(source, encoding="utf-8")
PY
