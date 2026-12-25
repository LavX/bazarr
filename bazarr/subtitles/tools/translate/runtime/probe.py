# coding=utf-8
"""The two calls the Translation page makes to a plugin's worker: a connection test and a model list.

Both are the plugin's own ``test`` and ``options`` methods, sent through the worker port the dispatcher uses.
While no worker is bound the page does not offer the test; one that is refused before it is sent, whatever the reason, is
settled at nothing.

Where a probe runs. Every ``test`` and ``options`` request goes to a worker started for that one call (see
``workers.PoolWorkers.call``), never to the long-lived worker that serves translations. The page asks about drafts that are
not saved, so the address can name a port the long-lived worker was not started with, and a probe that outlives its deadline
against a plugin that ignores the cancel ends the worker it runs in.

Secrets. A test sends what a translation would: the engine's stored secrets and the connection's, each only to
the addresses it was entered under. The caller (``TranslatorSettingsService.test_connection``) cuts them and takes
the settings they were cut against in one pass, and the probe sends that snapshot and reads nothing again. A
model list is asked for with a draft the person has not saved, so it carries no stored secret at all: an engine
that needs a key for its list answers nothing, and the page offers a text field instead of a list.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Mapping

from provider_hub.runtime.errors import RequestError, RequestTimeout

from . import wire, workers
from .failure import AttemptFailure
from .host_calls import ProbeUsage
from .settings_service import (
    OPEN_TEST,
    UNFINISHED_TEST,
    ProbeRequest,
    serving_plugin_id,
)

logger = logging.getLogger(__name__)

# What a plugin's answer to ``test`` may carry back to the page. Nothing else is read.
_TOKEN_KEYS = ("input_tokens", "output_tokens")


BUSY_TEST = "Other tests are running right now. Try the test again in a moment."
UNSTARTED_TEST = (
    "The translation engine could not take the test. Try again in a moment."
)
# The pool refuses to start more workers of a plugin that had several ended by force within the hour.
PAUSED_TEST = "Tests of this engine are paused because earlier ones had to be stopped. Try again in about {minutes} minutes."


def worker_probe(request: ProbeRequest) -> Mapping[str, Any]:
    """Ask the connection's plugin to check the credentials and model with one small request.

    The request is the whole snapshot: the settings, address, prices and secrets the caller checked together.
    Nothing is read again here, so the key that is sent is always the one cut for the address it goes to.

    Returns the answer ``TranslatorSettingsService`` reads: ``ok``, a ``message``, the tokens the request used
    when the plugin reports them, and ``sent: false`` for every refusal that happened before anything left
    Bazarr+ (no worker, too many one-call workers at once, a request that could not be encoded, one that would not
    start), so a priced test is settled at nothing.
    """
    port = workers.bound_port()
    if not workers.is_bound(port):
        return {"ok": False, "sent": False, "message": OPEN_TEST}
    from .usage import worst_case_micros

    meter = ProbeUsage(
        worst_case_micros(
            request.input_token_limit,
            request.output_token_limit,
            request.price_input_per_million,
            request.price_output_per_million,
        )
    )
    config_values = dict(request.values)
    if request.backend_type in (
        "openai_compatible",
        "anthropic",
        "openrouter",
        "gemini",
    ):
        configured_limit = config_values.get("max_tokens")
        config_values["max_tokens"] = (
            min(request.output_token_limit, configured_limit)
            if type(configured_limit) is int and configured_limit > 0
            else request.output_token_limit
        )
    config = {
        "settings": dict(request.engine_values),
        "connection": {
            "id": str(request.connection_id),
            "type": request.backend_type,
            "enabled": True,
            "settings": {
                **config_values,
                "model": request.model,
                "price_input_per_million": request.price_input_per_million,
                "price_output_per_million": request.price_output_per_million,
            },
        },
        "limits": {
            "input_tokens": request.input_token_limit,
            "output_tokens": request.output_token_limit,
        },
    }
    from . import ai_harness

    params: dict[str, Any] = {"config": config}
    if meter.maximum_micros > 0:
        params["budget"] = meter.maximum_micros / 1_000_000
    probe_secrets = dict(request.secrets)
    try:
        with ai_harness.leased_connection(config.get("connection"), probe_secrets):
            outcome = port.call(
                request.plugin_id,
                workers.TEST_OP,
                params,
                probe_secrets,
                timeout=request.timeout_seconds,
                context=meter,
            )
        value = (
            None
            if meter.refused_before_send
            else wire.unwrap(outcome.result, outcome.data)
        )
    except ai_harness.HarnessNotReadyError as error:
        return {"ok": False, "sent": False, "message": str(error)}
    except workers.NotSent as refused:
        if refused.code == "unverified_limit" and refused.retry_after:
            minutes = max(1, round(refused.retry_after / 60))
            return {
                "ok": False,
                "sent": False,
                "message": PAUSED_TEST.format(minutes=minutes),
            }
        return {
            "ok": False,
            "sent": False,
            "message": BUSY_TEST if refused.busy else UNSTARTED_TEST,
        }
    except RequestTimeout:
        if meter.refused_before_send:
            value = {"ok": False, "message": UNFINISHED_TEST}
        elif meter.reported and meter.hold is None:
            logger.debug(
                "The connection test ended after reporting usage: RequestTimeout"
            )
            value = {"ok": False, "message": UNFINISHED_TEST}
        else:
            return {
                "ok": False,
                "message": f"The back end did not answer within {round(request.timeout_seconds)} seconds.",
            }
    except (RequestError, AttemptFailure) as error:
        if not meter.refused_before_send:
            if not meter.reported or meter.hold is not None:
                raise
            logger.debug(
                "The connection test ended after reporting usage: %s",
                type(error).__name__,
            )
        value = {"ok": False, "message": UNFINISHED_TEST}
    if meter.refused_before_send:
        return {
            "ok": False,
            "sent": False,
            "cost_refused": True,
            "message": "The connection test's cost budget does not cover this request.",
        }
    if not isinstance(value, Mapping):
        value = {}
    if (
        value.get("ok") is False
        and not meter.reserved_once
        and not meter.reported
        and value.get("reason") == "budget_exhausted"
    ):
        message = value.get("message") if isinstance(value.get("message"), str) else ""
        return {"ok": False, "sent": False, "cost_refused": True, "message": message}
    if (
        value.get("ok") is False
        and not meter.reserved_once
        and not meter.reported
        and value.get("code") == "auth_required"
    ):
        message = value.get("message") if isinstance(value.get("message"), str) else ""
        return {"ok": False, "sent": False, "refused": True, "message": message}
    answer: dict[str, Any] = {
        "ok": value.get("ok") is True,
        "message": value.get("message")
        if isinstance(value.get("message"), str)
        else "",
    }
    for key in _TOKEN_KEYS:
        if key in value:
            answer[key] = value[key]
    if meter.reported and meter.hold is None:
        answer.update(tokens=meter.tokens, actual_micros=meter.actual_micros)
    return answer


def _clean_price(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 6)


def _normalize_option_item(item: Any) -> Any:
    """Translate plugin model-option pricing aliases to the host form's price fields."""
    if not isinstance(item, Mapping):
        return item
    out = dict(item)
    inp = _clean_price(out.get("price_input_per_million"))
    if inp is None:
        inp = _clean_price(out.get("prompt_price"))
    outp = _clean_price(out.get("price_output_per_million"))
    if outp is None:
        outp = _clean_price(out.get("completion_price"))
    sets = dict(out["sets"]) if isinstance(out.get("sets"), Mapping) else {}
    if inp is not None:
        out["price_input_per_million"] = inp
        sets.setdefault("price_input_per_million", inp)
    if outp is not None:
        out["price_output_per_million"] = outp
        sets.setdefault("price_output_per_million", outp)
    if sets:
        out["sets"] = sets
    return out


def worker_options(
    instance_id: int,
    backend_type: str,
    field_key: str,
    values: Mapping[str, Any],
    *,
    plugin_id: str | None = None,
):
    """The live choices a plugin offers for an ``options`` field, as ``{"items": [...]}``, or None when it has none.

    ``values`` are the draft's declared, non-secret values: the service has checked them against the manifest.
    """
    port = workers.bound_port()
    if not workers.is_bound(port):
        return None
    from app.database import database
    from .store import TranslatorStore

    # Read on the caller's own thread through the same scoped session the service reads through, so the session is
    # the caller's and is left alone: dropping it here would drop what the caller still holds.
    store = TranslatorStore(database)
    instance = store.get_instance(instance_id, fresh=True)
    if instance is None:
        return None
    resolved_plugin_id = (
        plugin_id.strip()
        if isinstance(plugin_id, str) and plugin_id.strip()
        else serving_plugin_id(instance)
    )
    if not resolved_plugin_id:
        return None
    engine_settings = dict(store.settings_of(instance))
    if backend_type:
        config: dict[str, Any] = {
            "settings": engine_settings,
            "connection": {
                "id": "",
                "type": backend_type,
                "enabled": True,
                "settings": dict(values),
            },
        }
    else:
        config = {"settings": {**engine_settings, **dict(values)}}
    from . import ai_harness

    options_secrets: dict[str, str] = {}
    try:
        with ai_harness.leased_connection(config.get("connection"), options_secrets):
            outcome = port.call(
                resolved_plugin_id,
                workers.OPTIONS_OP,
                {"field": field_key, "config": config},
                options_secrets,
                timeout=35.0,
            )
    except ai_harness.HarnessNotReadyError:
        return None
    except workers.NotSent:
        return None
    except Exception as error:
        logger.debug("A model list could not be fetched: %s", type(error).__name__)
        return None
    items = wire.unwrap(outcome.result, outcome.data)
    return (
        {"items": [_normalize_option_item(item) for item in items]}
        if isinstance(items, list)
        else None
    )


RESOLVE_MODEL_PRICING_OP = "resolve_model_pricing"


def worker_resolve_model_pricing(
    instance_id: int,
    backend_type: str,
    model: str,
    values: Mapping[str, Any],
    *,
    default_input_price: float = 0.0,
    default_output_price: float = 0.0,
    plugin_id: str | None = None,
) -> tuple[float, float] | None:
    """Ask a translator plugin's optional ``resolve_model_pricing`` op for USD per 1M prices."""
    port = workers.bound_port()
    if not workers.is_bound(port):
        return None
    resolved_plugin_id = (
        plugin_id.strip() if isinstance(plugin_id, str) and plugin_id.strip() else ""
    )
    if not resolved_plugin_id:
        from app.database import database
        from .store import TranslatorStore

        store = TranslatorStore(database)
        instance = store.get_instance(instance_id, fresh=True)
        if instance is None:
            return None
        resolved_plugin_id = serving_plugin_id(instance)
    if not resolved_plugin_id:
        return None
    def_in = _clean_price(default_input_price)
    def_out = _clean_price(default_output_price)
    params: dict[str, Any] = {
        "backend_type": str(backend_type or ""),
        "model": str(model or ""),
        "settings": dict(values),
        "default_price_input_per_million": def_in if def_in is not None else 0.0,
        "default_price_output_per_million": def_out if def_out is not None else 0.0,
    }
    try:
        outcome = port.call(
            resolved_plugin_id,
            RESOLVE_MODEL_PRICING_OP,
            params,
            {},
            timeout=15.0,
        )
    except workers.NotSent:
        return None
    except Exception as error:
        logger.debug(
            "Model pricing could not be resolved by plugin: %s",
            type(error).__name__,
        )
        return None
    try:
        answer = wire.unwrap(outcome.result, outcome.data)
    except Exception:
        return None
    if not isinstance(answer, Mapping):
        return None
    pin = _clean_price(answer.get("price_input_per_million"))
    pout = _clean_price(answer.get("price_output_per_million"))
    if pin is None or pout is None:
        return None
    return (pin, pout)
