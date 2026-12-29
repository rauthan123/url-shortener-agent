def policy_guardrail_gate(context: dict) -> tuple[bool, str]:
    text = str(context).lower()
    forbidden = ["drop table", "disable auth", "hardcoded_secret", "api_key="]
    for token in forbidden:
        if token in text:
            return False, f"Policy guardrail triggered: {token}"
    return True, "ok"
