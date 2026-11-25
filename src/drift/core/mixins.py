"""Reusable behavioral mixins for Drift domain models.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Layer 0: Core Behavioral Constraints
    - AlwaysTruthy: Mixin guaranteeing instances always evaluate to True in boolean contexts.
===============================================================================
"""


class AlwaysTruthy:
    """Mixin enforcing that instances always evaluate to True in boolean contexts.

    Python's data model evaluates collections (classes implementing `__len__`) as False
    when empty. Inheriting from `AlwaysTruthy` guarantees that `__bool__` returns True,
    enabling safe `a or default` idiom usage without risk of empty collection truncation.
    """

    def __bool__(self) -> bool:
        return True
