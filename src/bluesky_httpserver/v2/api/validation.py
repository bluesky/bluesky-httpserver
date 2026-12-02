"""Validation of the operations in a request body against the catalog."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from ..catalog import Catalog, InvalidParameters
from ..store import OperationSpec
from .models import OperationSubmission


class _Operation(Protocol):
    @property
    def operation_id(self) -> str: ...

    @property
    def operation_version(self) -> str: ...

    @property
    def parameters(self) -> Mapping[str, Any]: ...


def descriptor_shas(catalog: Catalog, operations: Sequence[_Operation]) -> list[str]:
    """Validate each operation against ``catalog``; return the hash of each one's descriptor, in order.

    Raises
    ------
    UnknownOperation
        The first operation that is not in the catalog.
    InvalidParameters
        Every parameter problem of every operation, each with its path in the request body, e.g.
        ``$.operations[1].parameters.num``.
    """
    shas: list[str] = []
    errors: list[dict[str, str]] = []
    for index, operation in enumerate(operations):
        try:
            descriptor = catalog.validate(
                operation.operation_id, operation.operation_version, operation.parameters
            )
        except InvalidParameters as exc:
            prefix = f"$.operations[{index}].parameters"
            errors.extend({**error, "path": prefix + error["path"][1:]} for error in exc.errors)
        else:
            shas.append(descriptor.sha256)
    if errors:
        raise InvalidParameters(errors)
    return shas


def operation_specs(catalog: Catalog, operations: Sequence[OperationSubmission]) -> list[OperationSpec]:
    """Validate submitted operations as `descriptor_shas` does; return each with its descriptor's hash."""
    shas = descriptor_shas(catalog, operations)
    return [
        OperationSpec(operation.operation_id, operation.operation_version, operation.parameters, sha)
        for operation, sha in zip(operations, shas, strict=True)
    ]
