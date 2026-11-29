"""Which workers may claim which task types.

Workers ask for task types by name, so the server, not the worker, must
decide what a key may take. TASK_TYPE_ROUTES is a semicolon list of
``pattern=identity|identity`` rules:

* ``pattern`` is an exact task type (``showrun_render``) or a prefix ending
  in ``*`` (``showrun_*``). The most specific matching rule wins: an exact
  match beats any prefix, and a longer prefix beats a shorter one.
* ``identity`` is ``worker:<name>`` (an operator key from WORKER_API_KEYS),
  ``worker:*`` (any operator key), ``user:<uuid>`` (every self-service key
  that user owns), ``user:*`` (any self-service key) or ``*`` (anyone).

Task types that no rule matches stay open to every worker, which keeps the
donated-GPU model working for generic types such as ``text_generation``.
When the variable is unset, DEFAULT_ROUTES applies: Showrun tasks carry
people's recordings and voices, so only operator keys may take them.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

DEFAULT_ROUTES = "showrun_*=worker:*"

_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]*\*?")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
ANONYMOUS = "worker:rollout-anonymous"


@dataclass(frozen=True)
class Route:
    pattern: str
    identities: frozenset[str]

    def matches(self, task_type: str) -> bool:
        if self.pattern.endswith("*"):
            return task_type.startswith(self.pattern[:-1])
        return task_type == self.pattern

    @property
    def specificity(self) -> tuple[int, int]:
        exact = not self.pattern.endswith("*")
        return (1 if exact else 0, len(self.pattern))


def _check_identity(identity: str) -> str:
    if identity in ("*", "worker:*", "user:*"):
        return identity
    kind, _, value = identity.partition(":")
    if kind == "worker" and _NAME.fullmatch(value):
        return identity
    if kind == "user":
        try:
            return f"user:{uuid.UUID(value)}"
        except ValueError:
            pass
    raise ValueError(f"TASK_TYPE_ROUTES: {identity!r} is not worker:<name>, worker:*, "
                     "user:<uuid>, user:* or *")


def parse_routes(spec: str | None) -> tuple[Route, ...]:
    if spec is None or not spec.strip():
        spec = DEFAULT_ROUTES
    routes = []
    for entry in filter(None, (e.strip() for e in spec.split(";"))):
        pattern, sep, who = entry.partition("=")
        pattern = pattern.strip()
        if not sep or not who.strip():
            raise ValueError(f"TASK_TYPE_ROUTES: {entry!r} needs pattern=identity")
        if pattern == "*" or not _PATTERN.fullmatch(pattern):
            raise ValueError(f"TASK_TYPE_ROUTES: {pattern!r} is not a task type or prefix*")
        identities = frozenset(_check_identity(i.strip()) for i in who.split("|") if i.strip())
        routes.append(Route(pattern, identities))
    return tuple(routes)


def caller_identities(caller) -> frozenset[str]:
    """The rule identities a worker caller (an auth.AuthUser) answers to."""
    if caller.owner_user_id is not None:
        return frozenset({f"user:{caller.owner_user_id}", "user:*", "*"})
    if caller.id == ANONYMOUS:
        # A missing key during the rollout window is nobody in particular.
        return frozenset({"anonymous"})
    return frozenset({caller.id, "worker:*", "*"})


def split_task_types(routes, identities, requested) -> tuple[list[str], list[str]]:
    """Split the requested task types into (allowed, refused) for this caller."""
    allowed, refused = [], []
    for task_type in requested:
        matching = [r for r in routes if r.matches(task_type)]
        if not matching:
            allowed.append(task_type)
            continue
        rule = max(matching, key=lambda r: r.specificity)
        (allowed if rule.identities & identities else refused).append(task_type)
    return allowed, refused
