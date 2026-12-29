import ipaddress
import re
from urllib.parse import urlsplit

ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
RESERVED_ALIASES = {"health", "docs", "urls", "r", "openapi", "redoc"}


def policy_guardrail_gate(context: dict) -> tuple[bool, str]:
    requirement = str(context.get("requirement", ""))
    if re.search(r"\b(drop|truncate)\s+table\b", requirement, re.IGNORECASE):
        return False, "Change-control blocked a destructive database request"
    if re.search(
        r"\b(disable|bypass)\s+(auth|security|approval)\b",
        requirement,
        re.IGNORECASE,
    ):
        return False, "Change-control blocked a request to bypass a control"

    target_url = context.get("target_url")
    if target_url:
        try:
            parsed = urlsplit(str(target_url))
            host = parsed.hostname
            address = ipaddress.ip_address(host) if host else None
        except ValueError:
            parsed = None
            host = None
            address = None
        if (
            not host
            or parsed is None
            or parsed.scheme not in {"http", "https"}
            or host.lower() == "localhost"
            or (
                address is not None
                and (
                    address.is_private
                    or address.is_loopback
                    or address.is_link_local
                    or address.is_reserved
                )
            )
        ):
            return False, "Security gate rejected a local or private URL target"

    custom_alias = context.get("custom_alias")
    if custom_alias is not None and (
        not isinstance(custom_alias, str)
        or not ALIAS_PATTERN.fullmatch(custom_alias)
        or custom_alias.lower() in RESERVED_ALIASES
    ):
        return False, "Security gate rejected an invalid or reserved alias"

    if context.get("tests_run") and context.get("test_exit_code") != 0:
        return False, "Verification gate requires a passing pytest exit code"
    if context.get("lint_run") and context.get("lint_exit_code") != 0:
        return False, "Verification gate requires a passing Ruff exit code"
    if context.get("stage") == "release" and not context.get("approval_granted"):
        return False, "Change-control gate requires explicit release approval"
    return True, "ok"
