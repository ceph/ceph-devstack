from contextlib import contextmanager
from unittest.mock import DEFAULT, AsyncMock, patch


@contextmanager
def passing_requirements(module: str, names: list[str]):
    """Patch requirement classes in `module` so every instance passes.

    Yields {name: class mock}; each class returns one shared instance, so
    `mocks[name].return_value.evaluate` covers every instance of that class.
    """
    with patch.multiple(module, **dict.fromkeys(names, DEFAULT)) as mocks:
        for mock in mocks.values():
            mock.return_value = AsyncMock(evaluate=AsyncMock(return_value=True))
        yield mocks


def fail(mock):
    mock.return_value.evaluate.return_value = False
