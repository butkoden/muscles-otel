from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import inspect
from collections.abc import Iterable, Mapping
import re
from time import perf_counter
from typing import Any, Iterator, Protocol, cast


SENSITIVE_ATTRIBUTE_PARTS = (
    "secret",
    "token",
    "password",
    "api_key",
    "authorization",
    "payload",
    "prompt",
    "query",
    "document",
    "chunk",
    "content",
    "body",
    "html",
    "text",
)


class _Executable(Protocol):
    def execute(self, *args: Any, **kwargs: Any) -> Any:
        ...


@dataclass(frozen=True)
class SpanRecord:
    name: str
    duration_ms: float
    attributes: dict[str, Any]
    status: str = "ok"
    events: list[dict[str, Any]] = field(default_factory=list)


class MusclesTracer:
    def __init__(self, enabled: bool = False, attributes: Mapping[str, Any] | None = None) -> None:
        self.enabled = enabled
        self.attributes = _redact_attributes(dict(attributes or {}))
        self.records: list[SpanRecord] = []

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[dict[str, Any] | None]:
        if not self.enabled:
            yield None
            return
        started = perf_counter()
        status = "ok"
        events: list[dict[str, Any]] = []
        safe_attributes = _redact_attributes({**self.attributes, **attributes})
        try:
            yield safe_attributes
        except Exception as exc:
            status = "error"
            safe_attributes["error.type"] = exc.__class__.__name__
            events.append({"name": "exception", "attributes": {"error.type": exc.__class__.__name__}})
            raise
        finally:
            duration_ms = (perf_counter() - started) * 1000.0
            self.records.append(
                SpanRecord(
                    name=name,
                    duration_ms=duration_ms,
                    attributes=_redact_attributes(safe_attributes),
                    status=status,
                    events=events,
                )
            )

    def instrument_call(self, span_name: str, callback, **attributes: Any):
        with self.span(span_name, **attributes):
            return callback()

    def find(self, name: str) -> list[SpanRecord]:
        return [record for record in self.records if record.name == name]


class OtelContextMixin:
    def execute(self, *args, **kwargs):
        tracer = kwargs.get("otel_tracer")
        if tracer is None:
            return cast(_Executable, super()).execute(*args, **kwargs)
        with tracer.span(
            "muscles.context.execute",
            **{
                "muscles.app": _app_name(getattr(self, "_owner", None)),
                "muscles.strategy": _strategy_name(getattr(self, "strategy", None)),
            },
        ):
            return cast(_Executable, super(OtelContextMixin, self)).execute(*args, **kwargs)


class OtelStrategyMixin:
    def execute(self, *args, **kwargs):
        tracer = kwargs.pop("otel_tracer", None)
        container = kwargs.get("container")
        if tracer is None:
            return cast(_Executable, super()).execute(*args, **kwargs)
        with tracer.span(
            "muscles.strategy.execute",
            **{
                "muscles.app": _app_name(container),
                "muscles.strategy": self.__class__.__name__,
            },
        ):
            return cast(_Executable, super(OtelStrategyMixin, self)).execute(*args, **kwargs)


def instrument_server_dispatch(
    tracer: MusclesTracer,
    callback,
    *,
    app_name: str | None = None,
    route_name: str | None = None,
    route_path: str | None = None,
    transport: str | None = None,
):
    return tracer.instrument_call(
        "muscles.server.dispatch",
        callback,
        **{
            "muscles.app": app_name,
            "muscles.route.name": route_name,
            "muscles.route.path": route_path,
            "muscles.transport": transport,
        },
    )


def instrument_action_dispatch(
    tracer: MusclesTracer,
    app,
    *,
    action_name: str,
    payload: dict[str, Any] | None = None,
    transport: str | None = None,
):
    from muscles.core import (
        ActionDispatcher,
        ActionError,
        ActionExecutionError,
        ActionPermissionDenied,
        ActionResult,
    )

    dispatcher = ActionDispatcher(app)
    action = dispatcher.registry.get_action(action_name)
    attributes = _action_attributes(app, action_name, transport)
    if action is None:
        return tracer.instrument_call(
            "muscles.action.execute",
            lambda: dispatcher.execute(action_name, payload or {}, transport=transport),
            **attributes,
        )

    value_holder: dict[str, Any] = {}

    def execute():
        context = _action_context(app, dispatcher.registry, action, transport)
        dispatcher._check_transport(action, transport)
        with tracer.span("muscles.action.validate", **attributes):
            dispatcher._validate(action, payload or {})
        with tracer.span("muscles.action.rules", **attributes):
            dispatcher._check_rules(action, payload or {}, context)
        with tracer.span("muscles.action.handler", **attributes):
            try:
                value = dispatcher._call_handler(action, payload or {}, context)
                if inspect.isawaitable(value):
                    close = getattr(value, "close", None)
                    if callable(close):
                        close()
                    raise ActionExecutionError(
                        action.name,
                        "Async action handlers are not supported by ActionDispatcher.execute; use an async dispatcher.",
                    )
            except ActionError:
                raise
            except PermissionError as exc:
                raise ActionPermissionDenied(action.name, str(exc)) from exc
            except Exception as exc:
                raise ActionExecutionError(action.name, str(exc)) from exc
        result = ActionResult(
            action_name=action.name,
            value=value,
            transport=transport,
            is_stream=_is_stream_result(value),
        )
        value_holder["result"] = result
        return result

    try:
        result = tracer.instrument_call("muscles.action.execute", execute, **attributes)
    finally:
        result = value_holder.get("result")
        if result is not None and tracer.records:
            execute_span = tracer.records[-1]
            if execute_span.name == "muscles.action.execute":
                execute_span.attributes["muscles.result.type"] = type(result.value).__name__
    return result


def _action_context(app, registry, action, transport):
    from muscles.core import ActionContext

    return ActionContext(application=app, registry=registry, action=action, transport=transport, metadata={})


def _action_attributes(app, action_name: str, transport: str | None) -> dict[str, Any]:
    try:
        from muscles.core import inspect_application

        contract = inspect_application(app)
    except Exception:
        contract = {}
    return {
        "muscles.app": contract.get("app") or _app_name(app),
        "muscles.runtime_mode": contract.get("runtime_mode"),
        "muscles.action.name": action_name,
        "muscles.transport": transport,
    }


def _app_name(app) -> str | None:
    if app is None:
        return None
    if isinstance(app, str):
        return app
    return app.__class__.__name__


def _strategy_name(strategy) -> str | None:
    if strategy is None:
        return None
    return getattr(strategy, "__name__", None) or strategy.__class__.__name__


def _redact_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    for key, value in attributes.items():
        if _is_sensitive_attribute_key(key):
            continue
        safe[key] = _redact_value(value)
    return safe


def _redact_value(value: Any) -> Any:
    """Redact nested telemetry values without mutating application objects."""

    if isinstance(value, Mapping):
        return _redact_attributes(dict(value))
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, set):
        return {_redact_value(item) for item in value}
    return value


def _is_sensitive_attribute_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in SENSITIVE_ATTRIBUTE_PARTS:
        return True
    tokens = [token for token in re.split(r"[^a-z0-9]+", lowered) if token]
    return any(token in SENSITIVE_ATTRIBUTE_PARTS for token in tokens)


def _is_stream_result(value: Any) -> bool:
    if isinstance(value, (str, bytes, dict, list, tuple)):
        return False
    return isinstance(value, Iterable)
