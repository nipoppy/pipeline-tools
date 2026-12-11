"""Convert a Boutiques descriptor from schema 0.5+styx to schema 0.5.

Needed until the Styx extensions are part of the Boutiques schema.
"""

from __future__ import annotations

import copy
import logging

STYX_SCHEMA_VERSION = "0.5+styx"
SCHEMA_VERSION = "0.5"

# top-level and File input fields that only exist in 0.5+styx
STYX_ONLY_KEYS = ("stdout-output", "stderr-output", "invocation-schema")
STYX_ONLY_FILE_KEYS = ("mutable", "resolve-parent")

LIST_KEYS = ("list", "list-separator", "min-list-entries", "max-list-entries")

logger = logging.getLogger(__name__)


def _strip_styx_file_keys(input_: dict) -> dict:
    for key in STYX_ONLY_FILE_KEYS:
        if input_.pop(key, None) is not None:
            logger.warning("Dropping %r from input %r", key, input_["id"])
    return input_


def _split_flag(command_line: str, value_key: str) -> tuple[str, str] | None:
    """Split ``command_line`` of the form "<flag><separator><value_key>".

    Returns the flag and the separator (" " or "="), or None if
    ``command_line`` has another form.
    """
    if not command_line.endswith(value_key):
        return None
    prefix = command_line[: -len(value_key)]
    for separator in (" ", "="):
        flag = prefix.removesuffix(separator)
        if flag != prefix and flag and not any(c in flag for c in " []"):
            return flag, separator
    return None


def _is_literal_flag(command_line: str) -> bool:
    return bool(command_line) and not any(c in command_line for c in " []")


def _flagged_input(sub: dict, outer: dict) -> dict | None:
    """Turn sub-command ``sub`` with one input after a flag into a plain input.

    The result takes its id, name, description and value-key from ``outer``.
    Returns None if ``sub`` has another form.
    """
    inner_inputs = sub.get("inputs") or []
    if len(inner_inputs) != 1:
        return None
    inner = inner_inputs[0]
    if not isinstance(inner["type"], str):
        return None
    split = _split_flag(sub["command-line"], inner["value-key"])
    if split is None:
        return None
    flag, separator = split

    new = _strip_styx_file_keys(copy.deepcopy(inner))
    for key in ("id", "name", "description", "value-key"):
        if key in outer:
            new[key] = outer[key]
    new["command-line-flag"] = flag
    if separator != " ":
        new["command-line-flag-separator"] = separator
    return new


def _convert_subcommand_input(input_: dict) -> dict:
    """Convert an input whose type is a single sub-command to a plain input."""
    sub = input_["type"]
    common = {k: input_[k] for k in ("id", "name", "description") if k in input_}
    common["value-key"] = input_["value-key"]

    # A flag alone, or a counted flag (action="count") if it is a list.
    if not sub.get("inputs") and _is_literal_flag(sub["command-line"]):
        flag = sub["command-line"]
        optional = input_.get("optional", False)
        if not input_.get("list"):
            return {
                **common,
                "type": "Flag",
                "command-line-flag": flag,
                "optional": optional,
            }
        # A list item is one argument, so each repetition of the flag is an item.
        list_fields = {k: input_[k] for k in LIST_KEYS if k in input_}
        return {
            **common,
            "type": "String",
            **list_fields,
            "value-choices": [flag],
            "optional": optional,
        }

    # An option with an optional value (nargs="?"). An empty list gives the bare flag.
    if not input_.get("list"):
        new = _flagged_input(sub, input_)
        if new is not None and not new.get("list"):
            new.update(
                {
                    "list": True,
                    "min-list-entries": 0,
                    "max-list-entries": 1,
                    "optional": input_.get("optional", False),
                }
            )
            return new

    raise ValueError(f"Cannot convert sub-command input {input_['id']!r}")


def _convert_union_variant(variant: dict, union_id: str) -> dict:
    """Convert one alternative of a sub-command union to an optional plain input."""
    inner_inputs = variant.get("inputs") or []

    # A flag alone, given as a String whose only choice is the flag.
    if len(inner_inputs) == 1:
        inner = inner_inputs[0]
        choices = inner.get("value-choices") or []
        if (
            variant["command-line"] == inner["value-key"]
            and inner["type"] == "String"
            and not inner.get("list")
            and len(choices) == 1
            and _is_literal_flag(str(choices[0]))
        ):
            new = {k: inner[k] for k in ("id", "name", "description") if k in inner}
            return {
                **new,
                "type": "Flag",
                "value-key": inner["value-key"],
                "command-line-flag": choices[0],
                "optional": True,
            }

    if not inner_inputs and _is_literal_flag(variant["command-line"]):
        return {
            "id": variant["id"],
            "name": variant.get("name", variant["id"]),
            "type": "Flag",
            "value-key": f"[{variant['id'].upper()}]",
            "command-line-flag": variant["command-line"],
            "optional": True,
        }

    if len(inner_inputs) == 1:
        new = _flagged_input(variant, inner_inputs[0])
        if new is not None:
            new["optional"] = True
            return new

    raise ValueError(
        f"Cannot convert alternative {variant.get('id')!r}"
        f" of sub-command union input {union_id!r}"
    )


def _convert_union_input(input_: dict) -> tuple[list[dict], dict]:
    """Convert a sub-command union input to plain inputs.

    Returns one optional input per alternative, and a mutually exclusive group
    of them.
    """
    if input_.get("list"):
        raise ValueError(f"Cannot convert repeated sub-command union {input_['id']!r}")
    members = [
        _convert_union_variant(variant, input_["id"]) for variant in input_["type"]
    ]
    group = {
        "id": input_["id"],
        "name": input_.get("name", input_["id"]),
        "members": [member["id"] for member in members],
        "mutually-exclusive": True,
    }
    if "description" in input_:
        group["description"] = input_["description"]
    if not input_.get("optional", False):
        group["one-is-required"] = True
    return members, group


def convert_descriptor(descriptor: dict) -> dict:
    """Return a copy of 0.5+styx ``descriptor`` that follows schema 0.5.

    A sub-command union becomes one input per alternative, in a mutually
    exclusive group. Raises ValueError if ``descriptor`` is not 0.5+styx or uses
    a sub-command that has no 0.5 equivalent.
    """
    if descriptor.get("schema-version") != STYX_SCHEMA_VERSION:
        raise ValueError(
            f"Expected schema-version {STYX_SCHEMA_VERSION!r},"
            f" got {descriptor.get('schema-version')!r}"
        )
    new = copy.deepcopy(descriptor)
    new["schema-version"] = SCHEMA_VERSION
    for key in STYX_ONLY_KEYS:
        if new.pop(key, None) is not None:
            logger.warning("Dropping %r", key)

    command_line = new["command-line"]
    inputs = []
    groups = []
    for input_ in new["inputs"]:
        input_type = input_["type"]
        if isinstance(input_type, str):
            inputs.append(_strip_styx_file_keys(input_))
        elif isinstance(input_type, dict):
            inputs.append(_convert_subcommand_input(input_))
        else:
            members, group = _convert_union_input(input_)
            value_key = input_["value-key"]
            if command_line.count(value_key) != 1:
                raise ValueError(
                    f"Expected {value_key!r} exactly once in the command-line"
                )
            command_line = command_line.replace(
                value_key, " ".join(member["value-key"] for member in members)
            )
            inputs.extend(members)
            groups.append(group)

    for key in ("id", "value-key"):
        values = [input_[key] for input_ in inputs]
        duplicates = sorted({value for value in values if values.count(value) > 1})
        if duplicates:
            raise ValueError(f"Duplicate input {key}s after conversion: {duplicates}")

    new["command-line"] = command_line
    new["inputs"] = inputs
    if groups:
        new["groups"] = new.get("groups", []) + groups
    return new
