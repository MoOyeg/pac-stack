"""Filters for the pac-stack playbook."""

import hashlib


def pac_pools(routes):
    """cli/account -> {pools: {name: ...}} as a list of cli/account/pool routes."""
    return [f"{login}/{pool}" for login, spec in (routes or {}).items() for pool in (spec.get("pools") or {})]


def pac_control_users(users, tokens):
    """The control API's users with the SHA-256 of each one's token (tokens in the same order)."""
    if len(users) != len(tokens):
        raise ValueError("one token per user")
    return [{"actor": u["actor"], "role": u["role"], "token_sha256": hashlib.sha256(t.encode()).hexdigest()}
            for u, t in zip(users, tokens)]


class FilterModule:
    def filters(self):
        return {"pac_pools": pac_pools, "pac_control_users": pac_control_users}
