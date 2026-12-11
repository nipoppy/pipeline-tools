"""Calls to an OpenAI-compatible chat completions API."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

import json5

logger = logging.getLogger(__name__)

ENV_LLM_API_KEY = "LLM_API_KEY"
ENV_LLM_MODEL = "LLM_MODEL"
ENV_LLM_BASE_URL = "LLM_BASE_URL"

# LLM API requests
LLM_TIMEOUT_SECONDS = 300
LLM_MAX_REQUEST_ATTEMPTS = 4
LLM_RETRY_DELAY_SECONDS = 10
# rate limits and server errors that may succeed when retried
RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}


@dataclass(frozen=True)
class LLMConfig:
    """Configuration for the LLM."""

    api_key: str
    model: str
    base_url: str


@dataclass
class RunStats:
    """LLM usage over one run."""

    n_llm_calls: int = 0
    llm_seconds: float = 0.0
    n_request_retries: int = 0
    start_time: float = field(default_factory=time.monotonic)


RUN_STATS = RunStats()


def reset_stats() -> None:
    """Start counting the LLM usage of a new run."""
    global RUN_STATS
    RUN_STATS = RunStats()


def llm_config_from_env() -> LLMConfig:
    """Get the LLM configuration from environment variables."""
    api_key = os.getenv(ENV_LLM_API_KEY, "")
    model = os.getenv(ENV_LLM_MODEL, "")
    base_url = os.getenv(ENV_LLM_BASE_URL, "")
    missing = [
        env_var
        for env_var, value in [
            (ENV_LLM_API_KEY, api_key),
            (ENV_LLM_MODEL, model),
            (ENV_LLM_BASE_URL, base_url),
        ]
        if not value
    ]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}."
        )
    return LLMConfig(api_key=api_key, model=model, base_url=base_url)


def call_llm(
    llm_config: LLMConfig, system_prompt: str, user_prompt: str, temperature: float = 0
) -> str:
    """Call an OpenAI-compatible chat completions API and return the text.

    Returns an empty string if the response has no content.
    """
    logger.debug(f"[call_llm] {user_prompt=!r}")
    url = f"{llm_config.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {llm_config.api_key}",
        "Content-Type": "application/json",
    }
    body = {
        "model": llm_config.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
    }
    data = json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    RUN_STATS.n_llm_calls += 1
    response_body = _send_request(request)
    try:
        choice = response_body["choices"][0]
        content = choice["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError) as error:
        raise RuntimeError(f"Unexpected LLM response: {response_body}") from error
    if not content:
        # returned as text so the caller's validation fails and asks again
        logger.warning(
            "LLM returned an empty response "
            f"(finish reason: {choice.get('finish_reason')})."
        )
        return ""
    return content


def _retry_delay(attempt: int, error: urllib.error.URLError | TimeoutError) -> int:
    """Return the seconds to wait before retrying after a failed ``attempt``.

    Uses the Retry-After header of ``error`` if it has one in seconds.
    """
    retry_after = None
    if isinstance(error, urllib.error.HTTPError):
        retry_after = error.headers.get("Retry-After")
    if retry_after and retry_after.isdigit():
        return int(retry_after)
    return LLM_RETRY_DELAY_SECONDS * 2**attempt


def _send_request(request: urllib.request.Request) -> Any:
    """Send ``request`` and return the parsed JSON response.

    Rate limits, server errors, timeouts and connection errors are retried up to
    LLM_MAX_REQUEST_ATTEMPTS times in total. Raises RuntimeError if all attempts
    fail or the error cannot be retried.
    """
    last_error: urllib.error.URLError | TimeoutError
    message: str
    for attempt in range(LLM_MAX_REQUEST_ATTEMPTS):
        start_time = time.monotonic()
        try:
            with urllib.request.urlopen(
                request, timeout=LLM_TIMEOUT_SECONDS
            ) as response:
                return json5.loads(response.read().decode())
        except urllib.error.HTTPError as error:
            message = f"HTTP {error.code}: {error.read().decode()}"
            if error.code not in RETRYABLE_HTTP_CODES:
                raise RuntimeError(f"LLM request failed with {message}") from error
            last_error = error
        except (urllib.error.URLError, TimeoutError) as error:
            # HTTPError is a URLError, so it must be caught first
            message = str(getattr(error, "reason", error))
            last_error = error
        finally:
            elapsed = time.monotonic() - start_time
            RUN_STATS.llm_seconds += elapsed
            logger.info(f"LLM request took {elapsed:.0f} seconds.")
        if attempt == LLM_MAX_REQUEST_ATTEMPTS - 1:
            break
        delay = _retry_delay(attempt, last_error)
        RUN_STATS.n_request_retries += 1
        logger.warning(
            f"LLM request failed ({message}). Retrying in {delay} seconds "
            f"(request {attempt + 1} of {LLM_MAX_REQUEST_ATTEMPTS})."
        )
        time.sleep(delay)
    raise RuntimeError(
        f"LLM request failed after {LLM_MAX_REQUEST_ATTEMPTS} attempts: {message}"
    ) from last_error
