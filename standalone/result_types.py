"""Which analyzer results may post to which CARE observation data types.

Step 3 matching, order-time approvals and posting all use these, so they cannot disagree.
CARE stores every value as a string with an optional unit, and has no comparator field.
"""

NUMBER = {"quantity", "decimal", "integer"}
TEXT = {"string", "text"}
UNIT_CHANGED = "The analyzer sent a different unit from the one matched to CARE. In Settings, open this analyzer, step 3, and check the test."


def _care(target):
    return target.get("permitted_data_type"), (target.get("permitted_unit") or {}).get(
        "code", ""
    )


def matches(target, analyzer_unit):
    """Whether an analyzer test in this unit may ever post to this definition or component."""
    kind, unit = _care(target)
    if kind in NUMBER:
        return analyzer_unit == unit
    # A text observation with no unit takes any test: numbers carry their unit in the text.
    return kind in TEXT and (not unit or analyzer_unit == unit)


def unsupported(title, target):
    kind = target.get("permitted_data_type")
    if kind not in NUMBER | TEXT:
        return f"CARE {title} is {kind}; analyzer results post only to number or text observations."
    return ""


def describe(title, target, analyzer_unit):
    """Step 3 note for a matched pair, only where CARE takes something other than a plain number."""
    kind, unit = _care(target)
    if kind in TEXT:
        extra = f" with {analyzer_unit} added" if analyzer_unit and not unit else ""
        return f"CARE {title} is text, so values like <5 are sent as written{extra}."
    return "CARE takes whole numbers only." if kind == "integer" else ""


def post_value(title, target, source):
    """(CARE value, "") for one analyzer result, or (None, reason to hold it for review)."""
    kind, unit = _care(target)
    typ = source["value_type"]
    title = title[:120]  # hold reasons are stored in 240 characters
    if reason := unsupported(title, target):
        return None, reason
    if typ == "missing":
        return None, "The analyzer sent no value. Check it before posting to CARE."
    if not matches(target, source["unit"]):
        return None, UNIT_CHANGED
    if kind in TEXT:
        text = source["comparator"] + source["value"]
        if typ == "numeric" and source["unit"] and not unit:
            text += " " + source["unit"]
        return {"value": text}, ""
    if typ != "numeric":
        return (
            None,
            f"CARE {title} takes only numbers, and the analyzer sent text. Enter it in CARE by hand, then dismiss it here.",
        )
    if source["comparator"]:
        return (
            None,
            f"CARE {title} takes only numbers, and the analyzer sent < or >. Enter it in CARE by hand, then dismiss it here.",
        )
    if kind == "integer" and not source["value"].lstrip("+-").isdigit():
        return None, f"CARE {title} expects a whole number."
    return {
        "value": source["value"],
        **({"unit": target["permitted_unit"]} if unit else {}),
    }, ""
