"""How a flow lives in a Yjs document while people edit it together (Phase 6.4).

The YAML flow file stays the source of truth on disk. While a flow is open, the server and every
browser keep a copy of it as a **Yjs document** (a CRDT): each person's changes go to the others
as small updates, and any two copies that have seen the same updates hold the same flow, in
whatever order the updates arrived. ``apps/web/src/lib/collab/model.ts`` is the same layout in
TypeScript; the two must agree.

The layout (version ``LAYOUT``) is chosen so that edits to different steps, different settings
of one step, and different places in one long text merge, and nothing is ever duplicated:

==============  =================================================================================
``flow``        a map of the flow's own fields: ``name``, ``settings``, ``version``, ``viewport``
                (each a JSON value) and ``description`` (a text)
``steps``       step id → a map per step: its fields (JSON values), ``description`` (a text),
                ``settings`` (a map: setting → JSON value, or a text for long text such as
                instructions and code, see ``TEXT_KEYS``) and ``#order`` (its place in the list)
``data``        Flow Data field name → ``{"o": place, "v": the field}``
``connections`` ``from->to[:exit]`` → ``{"o": place, "v": the connection}``
``positions``   step id → ``{"o": place, "v": {x, y}}`` (where each step sits on the canvas)
``notes``       note id → a map per sticky note: ``text`` (a text), its other fields, ``#order``
==============  =================================================================================

- **Only maps and texts, never arrays.** Lists of the spec are keyed maps with a place number
  (``o``), so two people adding steps at once both keep theirs, a step can't appear twice, and
  two copies started apart still merge key by key.
- **Leaves are JSON strings**, written by ``J``. Yjs and its Rust port (behind ``pycrdt``)
  encode numbers and objects differently (an object's key order, 3 against 3.0); a string is
  the same everywhere, and the value is compared after reading it back.
- **Long text is a Yjs text**, so two people typing in one Instructions box both keep what
  they typed. Other settings are replaced whole (the last change wins).

``apply_spec(doc, base, new)`` writes the difference between two forms of the flow into the
document. When the document holds ``base`` (the browser's own edits) the change is exact; when it
doesn't (a save from a client that wasn't live, a file changed on disk, a suggestion applied by
the server), fields that didn't change between ``base`` and ``new`` are left alone and a text
change is placed by its surrounding text: a three-way merge.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from pycrdt import Doc, Map, Text

LAYOUT = 1

# Settings whose text is edited in a box (instructions, prompts, code, queries): kept as Yjs
# texts so that two people can type in one. tests/test_collab.py checks this covers every
# setting the inspector shows as a template, textarea, code or SQL box.
TEXT_KEYS = frozenset(
    {"instructions", "system", "user", "body", "url", "code", "code_js", "question", "query"}
)
ROOTS = ("flow", "steps", "data", "connections", "positions", "notes")
ORDER = "#order"
# Spec fields kept in their own root rather than in ``flow``.
_COLLECTIONS = ("data", "steps", "connections", "canvas")
_TOP_ORDER = ("version", "name", "description", "settings", "data", "steps", "connections")
_STEP_ORDER = ("id", "type", "name", "description", "settings", "run")
# How much text on each side places a change in a text that others changed meanwhile (the
# longest that is found once wins).
_CONTEXTS = (32, 16, 8, 4)

_MISSING: Any = object()


def J(value: Any) -> str:
    """A leaf value as stored: compact JSON (what JSON.stringify writes for the same value)."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _unJ(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _norm(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return ("n", float(value))
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_norm(v) for v in value]
    return value


def _same(a: Any, b: Any) -> bool:
    """Equal as JSON values: 1 and 1.0 are the same number, true isn't 1, key order doesn't
    matter."""
    return _norm(a) == _norm(b)


def connection_key(conn: dict[str, Any]) -> str:
    exit_ = conn.get("exit")
    return f"{conn.get('from')}->{conn.get('to')}" + ("" if exit_ is None else f":{exit_}")


def roots(doc: Doc) -> dict[str, Map]:
    return {name: doc.get(name, type=Map) for name in ROOTS}


# ── reading the flow out of the document ───────────────────────────────────


def _leaf(value: Any) -> Any:
    if isinstance(value, Text):
        return str(value)
    if isinstance(value, Map):
        return {k: _leaf(v) for k, v in value.items()}
    return _unJ(value)


def _sort_key(order: Any, key: str) -> tuple[float, str]:
    try:
        return (float(order), key)
    except (TypeError, ValueError):
        return (0.0, key)


def _ordered_values(root: Map) -> list[tuple[str, Any]]:
    entries = []
    for key, raw in root.items():
        entry = _unJ(raw)
        if isinstance(entry, dict) and "v" in entry:
            entries.append((_sort_key(entry.get("o"), key), key, entry["v"]))
    return [(key, value) for _, key, value in sorted(entries, key=lambda e: e[0])]


def _ordered_maps(root: Map) -> list[tuple[str, Map]]:
    entries = []
    for key, item in root.items():
        if isinstance(item, Map):
            entries.append((_sort_key(_unJ(item.get(ORDER)), key), key, item))
    return [(key, item) for _, key, item in sorted(entries, key=lambda e: e[0])]


def _in_order(fields: dict[str, Any], order: Iterable[str]) -> dict[str, Any]:
    out = {k: fields[k] for k in order if k in fields}
    out.update({k: v for k, v in sorted(fields.items()) if k not in out})
    return out


def _item(item: Map, order: Iterable[str] = ()) -> dict[str, Any]:
    return _in_order({k: _leaf(v) for k, v in item.items() if k != ORDER}, order)


def to_spec(doc: Doc) -> dict[str, Any]:
    """The flow the document holds, as a spec dict (parse it with ``parse_spec``)."""
    r = roots(doc)
    top = {k: _leaf(v) for k, v in r["flow"].items() if k != "viewport" and not k.startswith("#")}
    out = _in_order(top, _TOP_ORDER)
    out["data"] = [value for _, value in _ordered_values(r["data"])]
    out["steps"] = [_item(item, _STEP_ORDER) for _, item in _ordered_maps(r["steps"])]
    out["connections"] = [value for _, value in _ordered_values(r["connections"])]
    canvas: dict[str, Any] = {
        "steps": dict(_ordered_values(r["positions"])),
        "notes": [_item(item, ("id", "text")) for _, item in _ordered_maps(r["notes"])],
    }
    canvas["viewport"] = _unJ(r["flow"]["viewport"]) if "viewport" in r["flow"] else None
    out["canvas"] = canvas
    return out


def is_empty(doc: Doc) -> bool:
    return not any(len(root) for root in roots(doc).values())


# ── writing a change into the document ───────────────────────────────────────


def _common(a: str, b: str) -> tuple[int, int]:
    """The lengths of the common start and (non-overlapping) common end of two texts."""
    start = 0
    limit = min(len(a), len(b))
    while start < limit and a[start] == b[start]:
        start += 1
    end = 0
    while end < limit - start and a[len(a) - 1 - end] == b[len(b) - 1 - end]:
        end += 1
    return start, end


def text_change(old: str, new: str) -> tuple[int, int, str]:
    """(start, end, inserted): replacing ``old[start:end]`` by ``inserted`` makes ``new``."""
    start, end = _common(old, new)
    return start, len(old) - end, new[start : len(new) - end]


def _replace(text: Text, current: str, start: int, end: int, inserted: str) -> None:
    # pycrdt counts positions in UTF-8 bytes.
    at = len(current[:start].encode("utf-8"))
    upto = len(current[:end].encode("utf-8"))
    if upto > at:
        del text[at:upto]
    if inserted:
        text.insert(at, inserted)


def patch_text(text: Text, base: str | None, new: str) -> bool:
    """Make the text say ``new``. Exact when it holds ``base``; otherwise the change from
    ``base`` to ``new`` is placed where the text around it is found (others' typing stays),
    and only when it can't be found does ``new`` replace the whole text. True if it changed."""
    current = str(text)
    if current == new:
        return False
    if base is None or current == base:
        _replace(text, current, *text_change(current, new))
        return True
    start, end, inserted = text_change(base, new)
    removed = base[start:end]
    for size in _CONTEXTS:
        before = base[max(0, start - size) : start]
        after = base[end : end + size]
        for left, right in ((before, after), (before, ""), ("", after)):
            probe = left + removed + right
            if not probe:
                continue
            at = current.find(probe)
            if at >= 0 and current.find(probe, at + 1) < 0:
                begin = at + len(left)
                _replace(text, current, begin, begin + len(removed), inserted)
                return True
    _replace(text, current, 0, len(current), new)
    return True


def _put(target: Map, key: str, old: Any, new: Any, text: bool = False) -> None:
    """Write one field: ``old`` is its value in the base, ``new`` in the new form."""
    if old is _MISSING and new is _MISSING:
        return
    if old is not _MISSING and new is not _MISSING and _same(old, new):
        return  # unchanged here: whatever the document holds stays
    current = target.get(key)
    if new is _MISSING:
        if key in target:
            del target[key]
        return
    if text and isinstance(new, str):
        if isinstance(current, Text):
            patch_text(current, old if isinstance(old, str) else None, new)
        else:
            target[key] = Text(new)
        return
    if isinstance(current, str) and _same(_unJ(current), new):
        return
    target[key] = J(new)


def _put_settings(step: Map, old: Any, new: Any) -> None:
    if not isinstance(new, dict):
        _put(step, "settings", old, new)
        return
    settings = step.get("settings")
    if not isinstance(settings, Map):
        settings = Map()
        step["settings"] = settings
        old = {}
    old = old if isinstance(old, dict) else {}
    for key in list(dict.fromkeys([*old, *new])):
        _put(settings, key, old.get(key, _MISSING), new.get(key, _MISSING), key in TEXT_KEYS)


def _put_step(item: Map, old: dict[str, Any], new: dict[str, Any]) -> None:
    for key in list(dict.fromkeys([*old, *new])):
        if key == "settings":
            _put_settings(item, old.get(key, _MISSING), new.get(key, _MISSING))
        else:
            _put(item, key, old.get(key, _MISSING), new.get(key, _MISSING), key == "description")


def _put_note(item: Map, old: dict[str, Any], new: dict[str, Any]) -> None:
    for key in list(dict.fromkeys([*old, *new])):
        _put(item, key, old.get(key, _MISSING), new.get(key, _MISSING), key == "text")


def _plan_places(
    held: dict[str, float], old_keys: list[str], new_keys: list[str]
) -> dict[str, float]:
    """The place numbers to write: for keys new in this change, between their neighbours'; for
    every key when the change reorders the ones that were there (or places run out)."""
    kept = set(old_keys) & set(new_keys) & set(held)
    if [k for k in old_keys if k in kept] != [k for k in new_keys if k in kept]:
        return {k: float(i) for i, k in enumerate(new_keys)}
    places = {k: held[k] for k in new_keys if k in kept}
    planned: dict[str, float] = {}
    for i, key in enumerate(new_keys):
        if key in places:
            continue
        before = next((places[k] for k in reversed(new_keys[:i]) if k in places), None)
        after = next((places[k] for k in new_keys[i + 1 :] if k in places), None)
        if before is not None and after is not None:
            place = (before + after) / 2
            if not before < place < after:
                return {k: float(n) for n, k in enumerate(new_keys)}
        elif before is not None:
            place = before + 1
        elif after is not None:
            place = after - 1
        else:
            place = 0.0
        places[key] = planned[key] = place
    return planned


def _sync_values(root: Map, old: list[tuple[str, Any]], new: list[tuple[str, Any]]) -> None:
    """A list kept as ``key → {"o": place, "v": value}``."""
    old_map, new_map = dict(old), dict(new)
    for key in old_map:
        if key not in new_map and key in root:
            del root[key]
    held = {}
    for key, raw in root.items():
        entry = _unJ(raw)
        if isinstance(entry, dict):
            held[key] = _sort_key(entry.get("o"), key)[0]
    planned = _plan_places(held, list(old_map), list(new_map))
    for key, value in new_map.items():
        before = old_map.get(key, _MISSING)
        place = planned.get(key)
        if before is _MISSING:
            root[key] = J({"o": place if place is not None else float(len(held)), "v": value})
            continue
        entry = _unJ(root.get(key)) if key in root else None
        if not isinstance(entry, dict):
            continue  # removed by someone else meanwhile: removing wins
        changed = not _same(before, value)
        if not changed and place is None:
            continue
        root[key] = J(
            {
                "o": place if place is not None else entry.get("o", 0),
                # moving it keeps a change someone else made to it meanwhile
                "v": value if changed else entry.get("v"),
            }
        )


def _sync_maps(
    root: Map,
    old: list[tuple[str, dict[str, Any]]],
    new: list[tuple[str, dict[str, Any]]],
    put: Callable[[Map, dict[str, Any], dict[str, Any]], None],
) -> None:
    """A list of items each kept as a map (steps, notes), with its place in ``#order``."""
    old_map, new_map = dict(old), dict(new)
    for key in old_map:
        if key not in new_map and key in root:
            del root[key]
    held = {}
    for key, item in root.items():
        if isinstance(item, Map):
            held[key] = _sort_key(_unJ(item.get(ORDER)), key)[0]
    planned = _plan_places(held, list(old_map), list(new_map))
    for key, value in new_map.items():
        before = old_map.get(key)
        if before is None:
            item = Map()
            root[key] = item
            put(item, {}, value)
            planned.setdefault(key, float(len(held)))
        else:
            item = root.get(key)
            if not isinstance(item, Map):
                continue  # removed by someone else meanwhile: removing wins
            put(item, before, value)
        if key in planned:
            item[ORDER] = J(planned[key])


def _listed(items: Any, key: Callable[[dict[str, Any]], str]) -> list[tuple[str, Any]]:
    return [(key(item), item) for item in items or [] if isinstance(item, dict)]


def apply_spec(doc: Doc, base: dict[str, Any] | None, new: dict[str, Any]) -> None:
    """Write the change from ``base`` to ``new`` (spec dicts, as ``spec_json`` gives them) into
    the document, in one transaction. ``base`` None: the document is empty (seeding it)."""
    base = base or {}
    r = roots(doc)
    with doc.transaction():
        for key in list(dict.fromkeys([*base, *new])):
            if key in _COLLECTIONS:
                continue
            _put(
                r["flow"],
                key,
                base.get(key, _MISSING),
                new.get(key, _MISSING),
                key == "description",
            )
        old_canvas = base.get("canvas") or {}
        new_canvas = new.get("canvas") or {}
        viewports = [c.get("viewport") for c in (old_canvas, new_canvas)]
        _put(r["flow"], "viewport", *(_MISSING if v is None else v for v in viewports))
        _sync_values(
            r["data"],
            _listed(base.get("data"), lambda f: str(f.get("name"))),
            _listed(new.get("data"), lambda f: str(f.get("name"))),
        )
        _sync_values(
            r["connections"],
            _listed(base.get("connections"), connection_key),
            _listed(new.get("connections"), connection_key),
        )
        _sync_values(
            r["positions"],
            list((old_canvas.get("steps") or {}).items()),
            list((new_canvas.get("steps") or {}).items()),
        )
        _sync_maps(
            r["steps"],
            _listed(base.get("steps"), lambda s: str(s.get("id"))),
            _listed(new.get("steps"), lambda s: str(s.get("id"))),
            _put_step,
        )
        _sync_maps(
            r["notes"],
            _listed(old_canvas.get("notes"), lambda n: str(n.get("id"))),
            _listed(new_canvas.get("notes"), lambda n: str(n.get("id"))),
            _put_note,
        )


def seed(doc: Doc, spec: dict[str, Any]) -> None:
    """Fill an empty document with a flow."""
    with doc.transaction():
        apply_spec(doc, None, spec)
        doc.get("flow", type=Map)["#layout"] = J(LAYOUT)


def new_doc() -> Doc:
    """A document with a client id JavaScript can hold exactly (Yjs uses 32-bit ids)."""
    import secrets

    return Doc(client_id=secrets.randbits(31) + 1)


def doc_from(update: bytes | None) -> Doc:
    doc = new_doc()
    if update:
        doc.apply_update(update)
    return doc


def change_update(state: bytes, base: dict[str, Any] | None, new: dict[str, Any]) -> bytes:
    """The update that writes the change from ``base`` to ``new`` into a document whose whole
    state is ``state``, worked out on a copy (nothing changes until the update is applied)."""
    copy = doc_from(state)
    before = copy.get_state()
    apply_spec(copy, base, new)
    return copy.get_update(before)
