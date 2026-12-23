INTENT_POLICY_SECTIONS = {
    "refund": ["refund"],
    "return": ["refund"],
    "cancellation": ["refund"],
    "shipping": ["shipping", "refund"],
    "product": ["shipping", "refund"],
    "warranty": ["refund"],
    "other": ["refund", "shipping"],
}

SECTION_TITLES = {
    "refund": "REFUND / RETURN / CANCELLATION POLICY",
    "shipping": "SHIPPING POLICY",
}


def select_policies(store: dict, intent: str) -> str:
    intent = (intent or "other").strip().lower()
    keys = INTENT_POLICY_SECTIONS.get(intent, INTENT_POLICY_SECTIONS["other"])
    policies = store.get("policies") or {}

    blocks = []
    seen = set()
    for key in keys:
        if key in seen:
            continue
        seen.add(key)
        text = (policies.get(key) or "").strip()
        if text:
            title = SECTION_TITLES.get(key, key.upper() + " POLICY")
            blocks.append(f"### {title}\n{text}")

    blocks.append(
        "### POLICY NOTE\n"
        "Healtence does NOT have a separate warranty policy. "
        "Damaged, defective, or incorrect items must be reported within 48 hours "
        "of delivery with order number and clear photos for replacement or full refund "
        "under the Refund Policy."
    )

    return "\n\n".join(blocks).strip() or "No policy on file."