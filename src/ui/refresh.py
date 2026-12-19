from collections.abc import Callable
from typing import Any, Protocol, cast

from nicegui.awaitable_response import AwaitableResponse


class _RefreshableView(Protocol):
    def refresh(self) -> AwaitableResponse: ...


def refresh_view(view: Callable[..., Any]) -> AwaitableResponse:
    """Refresh a decorated view when Pylance sees its forward reference as a plain function."""
    return cast(_RefreshableView, view).refresh()
