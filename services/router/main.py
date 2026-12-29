#!/usr/bin/env python3
"""Bedrock Router Service — ECS-ready proxy with dual backend (Mantle + Converse API)."""

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import secrets
import signal
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
import boto3
from aiohttp import web
from aiohttp.client_exceptions import ClientConnectionResetError
from aws_bedrock_token_generator import provide_token
from botocore.config import Config as BotoConfig
from PIL import Image

# Explicitly set Pillow decompression bomb limit (~178M pixels).
# This prevents malicious images from consuming excessive memory during decode.
Image.MAX_IMAGE_PIXELS = 178_956_970


# Maximum image size (bytes) before we resize — Bedrock Converse limit is 3.75 MB per image.
# Use a conservative threshold to leave room for re-encoding overhead.
_MAX_IMAGE_BYTES = 3_500_000  # 3.5 MB

# Pixel dimension limits from Anthropic Claude Vision API:
#   - 1-20 images per request: max 8000px per side
#   - 21+ images per request:  max 2000px per side
# See: https://platform.claude.com/docs/en/build-with-claude/vision
_MAX_DIMENSION_SINGLE = 8000  # ≤20 images
_MAX_DIMENSION_MANY = 2000  # >20 images
_MANY_IMAGE_THRESHOLD = 20  # image count that triggers the stricter limit


def _maybe_resize_image(
    image_bytes: bytes, fmt: str, image_count: int = 1
) -> tuple[bytes, str]:
    """Resize an image if it exceeds Bedrock Converse API limits.

    Handles two limits:
    1. File size: 3.75 MB per image
    2. Pixel dimensions: 2000px max per side when request contains multiple images

    Returns (possibly resized image bytes, format string).
    Converts PNG to JPEG when compression is needed for better size reduction.
    Note: animated GIFs lose animation; WebP is converted to JPEG.
    """
    original_size = len(image_bytes)
    try:
        img = Image.open(io.BytesIO(image_bytes))
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
        log.warning(
            "Rejected decompression bomb image",
            extra={"error": str(e), "image_bytes": original_size},
        )
        raise
    except Exception as e:
        log.warning(
            "Image decode failed, passing through original",
            extra={"error": str(e), "image_bytes": original_size, "image_format": fmt},
        )
        return image_bytes, fmt

    original_dimensions = f"{img.width}x{img.height}"

    # Check if we need dimension capping
    # >20 images: 2000px limit; ≤20 images: 8000px limit
    max_dim = (
        _MAX_DIMENSION_MANY
        if image_count > _MANY_IMAGE_THRESHOLD
        else _MAX_DIMENSION_SINGLE
    )
    needs_dimension_cap = img.width > max_dim or img.height > max_dim
    needs_size_reduction = original_size > _MAX_IMAGE_BYTES

    if not needs_dimension_cap and not needs_size_reduction:
        log.info(
            "Image received",
            extra={
                "image_format": fmt,
                "image_bytes": original_size,
                "image_dimensions": original_dimensions,
                "image_count_in_request": image_count,
                "max_dimension_allowed": max_dim,
                "resized": False,
            },
        )
        return image_bytes, fmt

    # Convert RGBA to RGB for JPEG compatibility
    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    # Apply dimension cap first if needed
    if needs_dimension_cap:
        ratio = min(max_dim / img.width, max_dim / img.height)
        new_size = (int(img.width * ratio), int(img.height * ratio))
        img = img.resize(new_size, Image.LANCZOS)

    # Encode as JPEG
    out_fmt = "jpeg"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, optimize=True)
    result = buf.getvalue()

    # If still too large in bytes, progressively downscale
    if len(result) > _MAX_IMAGE_BYTES:
        scale = 0.8
        current_img = img
        while len(result) > _MAX_IMAGE_BYTES and scale > 0.2:
            new_size = (int(current_img.width * scale), int(current_img.height * scale))
            resized = current_img.resize(new_size, Image.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=80, optimize=True)
            result = buf.getvalue()
            scale -= 0.1

        if len(result) > _MAX_IMAGE_BYTES:
            log.warning(
                "Image still exceeds size limit after max downscaling",
                extra={"resized_bytes": len(result), "max_bytes": _MAX_IMAGE_BYTES},
            )

    # Get final dimensions from the result
    final_img = Image.open(io.BytesIO(result))
    final_dimensions = f"{final_img.width}x{final_img.height}"

    reasons = []
    if needs_dimension_cap:
        reasons.append("dimension_cap")
    if needs_size_reduction:
        reasons.append("size_reduction")

    log.info(
        "Image resized",
        extra={
            "original_format": fmt,
            "original_bytes": original_size,
            "original_dimensions": original_dimensions,
            "resized_bytes": len(result),
            "resized_dimensions": final_dimensions,
            "resized_format": out_fmt,
            "reasons": reasons,
            "image_count_in_request": image_count,
            "resized": True,
        },
    )
    return result, out_fmt


# Structured JSON logging for CloudWatch
_DEFAULT_LOG_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__)


class JSONFormatter(logging.Formatter):
    def format(self, record):
        log_data = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # Capture all extra fields passed via extra={...}
        for key, value in record.__dict__.items():
            if key not in _DEFAULT_LOG_ATTRS and key not in log_data:
                log_data[key] = value
        # Include stack trace if present (from log.exception())
        if record.exc_info and record.exc_info[0] is not None:
            log_data["traceback"] = self.formatException(record.exc_info)
        return json.dumps(log_data, default=str)


# Setup logging
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(JSONFormatter())
log = logging.getLogger("bedrock-router")
log.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
log.handlers = [handler]

MANTLE_URL = os.environ.get(
    "BEDROCK_MANTLE_URL", "https://bedrock-mantle.us-east-1.api.aws"
)
SERVICE_VERSION = os.environ.get("SERVICE_VERSION", "1.0.0")

# ---------------------------------------------------------------------------
# Version policy cache — for server-side version enforcement (426 Upgrade Required)
# ---------------------------------------------------------------------------
DISTRIBUTION_BUCKET = os.environ.get("DISTRIBUTION_BUCKET", "")
DISTRIBUTION_DOMAIN = os.environ.get("DISTRIBUTION_DOMAIN", "")
_version_policy = {"minimum": None, "fetched_at": 0}
VERSION_POLICY_TTL = 300  # 5 minutes


def _parse_semver(v):
    """Parse a semver string like '1.2.3' into a tuple (major, minor, patch)."""
    v = v.lstrip("v")
    parts = v.split(".", 2)
    if len(parts) != 3:
        return None
    try:
        patch_str = parts[2].split("-")[0].split("+")[0]
        return (int(parts[0]), int(parts[1]), int(patch_str))
    except (ValueError, IndexError):
        return None


def _fetch_version_policy():
    """Fetch version.json from S3 and cache the minimum version."""
    now = time.time()
    if (
        _version_policy["minimum"] is not None
        and now < _version_policy["fetched_at"] + VERSION_POLICY_TTL
    ):
        return _version_policy["minimum"]

    if not DISTRIBUTION_BUCKET:
        return None

    try:
        s3 = boto3.client("s3", config=BotoConfig(signature_version="s3v4"))
        resp = s3.get_object(Bucket=DISTRIBUTION_BUCKET, Key="downloads/version.json")
        manifest = json.loads(resp["Body"].read().decode("utf-8"))
        _version_policy["minimum"] = manifest.get("minimum", "")
        _version_policy["fetched_at"] = now
        log.info(
            "Refreshed version policy", extra={"minimum": _version_policy["minimum"]}
        )
        return _version_policy["minimum"]
    except Exception as e:
        log.warning("Failed to fetch version policy", extra={"error": str(e)})
        # Return cached value if available, None otherwise
        return _version_policy["minimum"]


@web.middleware
async def version_gate_middleware(request, handler):
    """Reject requests from clients below the minimum supported version."""
    path = request.path

    # Skip health checks and the self-update endpoint (blocked clients must be
    # able to update themselves)
    if (
        path in ("/health", "/ready")
        or path.startswith("/health/")
        or path.startswith("/v1/update/")
    ):
        return await handler(request)

    client_version = request.headers.get("X-Client-Version", "")

    # Allow requests without the header (backward compat with old clients)
    if not client_version:
        return await handler(request)

    # Allow dev builds
    if client_version == "dev":
        return await handler(request)

    # Fetch minimum version (cached)
    loop = asyncio.get_event_loop()
    minimum = await loop.run_in_executor(_executor, _fetch_version_policy)

    if not minimum:
        return await handler(request)

    client_parsed = _parse_semver(client_version)
    min_parsed = _parse_semver(minimum)

    if client_parsed is None or min_parsed is None:
        # Can't parse — allow through
        return await handler(request)

    if client_parsed < min_parsed:
        log.warning(
            "Client version rejected",
            extra={
                "client_version": client_version,
                "minimum_version": minimum,
                "path": path,
            },
        )
        download_hint = ""
        if DISTRIBUTION_DOMAIN:
            download_hint = (
                f"\n"
                f"Or download the latest installer from:\n"
                f"\n"
                f"  https://{DISTRIBUTION_DOMAIN}"
            )
        return web.json_response(
            {
                "error": {
                    "message": (
                        f"Your opencode-auth client (v{client_version}) is below the minimum "
                        f"required version (v{minimum}). Run the following to update:\n"
                        f"\n"
                        f"  opencode-auth update && oc"
                        f"{download_hint}"
                    ),
                    "type": "version_error",
                    "code": "client_outdated",
                    "minimum_version": minimum,
                    "your_version": client_version,
                    "update_command": "opencode-auth update && oc",
                }
            },
            status=426,
        )

    return await handler(request)


# Model mapping — override via BEDROCK_MODEL_MAP env var (JSON string)
DEFAULT_MODEL_MAP = {
    # Anthropic (Converse API path)
    "claude-opus": "us.anthropic.claude-opus-4-6-v1",
    "bedrock/claude-opus": "us.anthropic.claude-opus-4-6-v1",
    "claude-opus-46": "us.anthropic.claude-opus-4-6-v1",
    "bedrock/claude-opus-46": "us.anthropic.claude-opus-4-6-v1",
    "claude-opus-1m": "us.anthropic.claude-opus-4-6-v1",
    "bedrock/claude-opus-1m": "us.anthropic.claude-opus-4-6-v1",
    "claude-opus-47": "us.anthropic.claude-opus-4-7",
    "bedrock/claude-opus-47": "us.anthropic.claude-opus-4-7",
    "claude-opus-48": "us.anthropic.claude-opus-4-8",
    "bedrock/claude-opus-48": "us.anthropic.claude-opus-4-8",
    "claude-opus-5": "us.anthropic.claude-opus-5",
    "bedrock/claude-opus-5": "us.anthropic.claude-opus-5",
    "claude-opus-55": "us.anthropic.claude-opus-5-5",
    "bedrock/claude-opus-55": "us.anthropic.claude-opus-5-5",
    "claude-sonnet": "us.anthropic.claude-sonnet-4-6",
    "bedrock/claude-sonnet": "us.anthropic.claude-sonnet-4-6",
    "claude-sonnet-1m": "us.anthropic.claude-sonnet-4-6",
    "bedrock/claude-sonnet-1m": "us.anthropic.claude-sonnet-4-6",
    "claude-sonnet-45": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "bedrock/claude-sonnet-45": "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    # Moonshot AI (Mantle path)
    "kimi-k25": "moonshotai.kimi-k2.5",
    "bedrock/kimi-k25": "moonshotai.kimi-k2.5",
    "bedrock/kimi-k2-thinking": "moonshotai.kimi-k2-thinking",
    # DeepSeek (Mantle path)
    "deepseek-v3": "deepseek.v3.2",
    "bedrock/deepseek-v3": "deepseek.v3.2",
    # MiniMax (Mantle path)
    "minimax-m2": "minimax.minimax-m2.1",
    "bedrock/minimax-m2": "minimax.minimax-m2.1",
    # Z AI / Zhipu (Mantle path)
    "glm-4": "zai.glm-4.7",
    "bedrock/glm-4": "zai.glm-4.7",
    "glm-4-flash": "zai.glm-4.7-flash",
    "bedrock/glm-4-flash": "zai.glm-4.7-flash",
    # Qwen / Alibaba (Mantle path)
    "qwen3-coder": "qwen.qwen3-coder-next",
    "bedrock/qwen3-coder": "qwen.qwen3-coder-next",
    # OpenAI (Converse API path on bedrock-runtime — Mantle Chat Completions
    # rejects function tools for this model, so we use Converse like Anthropic)
    "gpt-6-astra": "us.openai.gpt-6-astra",
    "bedrock/gpt-6-astra": "us.openai.gpt-6-astra",
}

# Models that require the 1M context window beta flag.
# When these model names are requested, the router injects
# "anthropic_beta": ["context-1m-2025-08-07"] into additionalModelRequestFields
# so that Bedrock enables the extended 1M token context window.
CONTEXT_1M_MODELS = {
    "claude-opus-1m",
    "bedrock/claude-opus-1m",
    "claude-sonnet-1m",
    "bedrock/claude-sonnet-1m",
}

# Models that require the newer "adaptive" thinking shape instead of the legacy
# "enabled" + budget_tokens shape. Claude Opus 4.7+ reject
# additionalModelRequestFields.thinking.type == "enabled" and instead expect
# thinking.type == "adaptive" plus output_config.effort to control reasoning.
ADAPTIVE_THINKING_MODELS = {
    "claude-opus-47",
    "bedrock/claude-opus-47",
    "claude-opus-48",
    "bedrock/claude-opus-48",
    "claude-opus-5",
    "bedrock/claude-opus-5",
    "claude-opus-55",
    "bedrock/claude-opus-55",
}

# Map OpenAI-style reasoning_effort / thinking budget to the discrete effort
# levels accepted by output_config.effort on adaptive-thinking models.
def _effort_from_request(body) -> str:
    effort = body.get("reasoning_effort")
    if isinstance(effort, str) and effort.lower() in ("low", "medium", "high"):
        return effort.lower()
    budget = (body.get("thinking") or {}).get("budget_tokens")
    if isinstance(budget, int):
        if budget <= 4096:
            return "low"
        if budget <= 16384:
            return "medium"
        return "high"
    return "medium"

_model_map = None


def get_model_map():
    global _model_map
    if _model_map is None:
        override = os.environ.get("BEDROCK_MODEL_MAP")
        _model_map = json.loads(override) if override else DEFAULT_MODEL_MAP
    return _model_map


# Token cache — provide_token() uses IAM role via SigV4
_token = {"value": None, "expires": 0}
TOKEN_TTL = 3600  # 1 hour refresh


def get_token():
    now = time.time()
    if _token["value"] and now < _token["expires"]:
        return _token["value"]
    tok = provide_token()
    _token["value"] = tok
    _token["expires"] = now + TOKEN_TTL
    log.info("Refreshed Bedrock token", extra={"ttl_seconds": TOKEN_TTL})
    return tok


# ---------------------------------------------------------------------------
# Anthropic / Bedrock Converse API support
# ---------------------------------------------------------------------------

_bedrock_client = None
_executor = ThreadPoolExecutor(max_workers=4)


def is_anthropic_model(model_id):
    """Check if a resolved model ID targets an Anthropic model."""
    return model_id.startswith("anthropic.") or model_id.startswith("us.anthropic.")


def is_openai_model(model_id):
    """Check if a resolved model ID targets an OpenAI model (e.g. GPT-6 Astra)."""
    return model_id.startswith("openai.") or model_id.startswith("us.openai.")


def is_converse_model(model_id):
    """Check if a resolved model ID should be served via the Bedrock Converse API.

    Anthropic models use Converse for full protocol translation and prompt
    caching. OpenAI models (e.g. ``us.openai.gpt-6-astra``) also use Converse on
    ``bedrock-runtime``: Bedrock Mantle's Chat Completions route rejects function
    tools for GPT-6 Astra (it requires ``/v1/responses``), whereas Converse
    supports tool use natively. See the GPT-6 Astra model card:
    https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-astra.html
    """
    return is_anthropic_model(model_id) or is_openai_model(model_id)


def get_bedrock_client():
    """Lazy-init a boto3 bedrock-runtime client with extended read timeout."""
    global _bedrock_client
    if _bedrock_client is None:
        region = os.environ.get("AWS_REGION", "us-east-1")
        _bedrock_client = boto3.client(
            "bedrock-runtime",
            region_name=region,
            config=BotoConfig(
                read_timeout=900,
                connect_timeout=10,
                retries={"max_attempts": 3},
            ),
        )
        log.info("Initialized Bedrock runtime client", extra={"region": region})
    return _bedrock_client


def translate_openai_to_converse(body, enable_cache=False, original_model=None):
    """Convert an OpenAI chat-completion request body to Bedrock Converse API params.

    Args:
        body: OpenAI-format request body (with model already mapped to Bedrock ID).
        enable_cache: Whether to inject cachePoint hints for prompt caching.
        original_model: The pre-mapped model name from the client request.
            Used to determine whether to inject the 1M context beta flag.
    """
    messages = body.get("messages", [])

    # Pre-count total images across all messages to determine if
    # Bedrock's many-image dimension limits (2000px) apply.
    total_image_count = 0
    for msg in messages:
        msg_content = msg.get("content", "")
        if isinstance(msg_content, list):
            total_image_count += sum(
                1
                for part in msg_content
                if isinstance(part, dict) and part.get("type") == "image_url"
            )

    # Separate system messages
    system_blocks = []
    converse_messages = []

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")

        if role == "system":
            if isinstance(content, str):
                system_blocks.append({"text": content})
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, str):
                        system_blocks.append({"text": part})
                    elif isinstance(part, dict) and part.get("type") == "text":
                        system_blocks.append({"text": part["text"]})
            continue

        if role == "tool":
            # Tool results map to user role with toolResult content block.
            # Multiple consecutive tool messages must merge into ONE user
            # message — Converse API requires strictly alternating roles.
            tool_call_id = msg.get("tool_call_id", "")
            result_content = (
                content if isinstance(content, str) else json.dumps(content)
            )
            tool_result_block = {
                "toolResult": {
                    "toolUseId": tool_call_id,
                    "content": [{"text": result_content}],
                }
            }
            if converse_messages and converse_messages[-1]["role"] == "user":
                converse_messages[-1]["content"].append(tool_result_block)
            else:
                converse_messages.append(
                    {
                        "role": "user",
                        "content": [tool_result_block],
                    }
                )
            continue

        # Convert content to Converse format
        converse_content = _translate_content(content, total_image_count)

        # Strip empty text blocks — Converse API rejects blank text fields.
        # This commonly occurs when a streaming response is interrupted and the
        # client saves an assistant message with content: "".
        converse_content = [
            b for b in converse_content if not ("text" in b and not b["text"])
        ]

        # Handle assistant messages with tool_calls
        if role == "assistant" and "tool_calls" in msg:
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                args_str = fn.get("arguments", "{}")
                try:
                    args_json = json.loads(args_str)
                except (json.JSONDecodeError, TypeError):
                    args_json = {"raw": args_str}
                converse_content.append(
                    {
                        "toolUse": {
                            "toolUseId": tc.get("id", ""),
                            "name": fn.get("name", ""),
                            "input": args_json,
                        }
                    }
                )

        # If stripping left no content blocks (e.g. interrupted assistant
        # message with only empty text), use a placeholder.  Converse requires
        # at least one content block per message and strict role alternation,
        # so we cannot simply drop the message.
        if not converse_content:
            converse_content = [{"text": "."}]

        converse_messages.append({"role": role, "content": converse_content})

    # Guard against assistant-message "prefill": Converse (and newer Claude
    # models such as Opus 4.7+) reject a conversation that ends on an assistant
    # turn with:
    #   "This model does not support assistant message prefill. The
    #    conversation must end with a user message."
    # This happens when a streaming response is interrupted and the client
    # (opencode) re-sends the history ending with the partial assistant message
    # to continue it. Append a minimal user turn so the request is valid and the
    # model continues its response instead of the stream erroring out.
    if converse_messages and converse_messages[-1]["role"] == "assistant":
        converse_messages.append(
            {"role": "user", "content": [{"text": "Please continue."}]}
        )

    # Inject a cachePoint on the second-to-last user turn so the entire
    # conversation prefix is cached between requests.  Anthropic allows up
    # to 4 breakpoints; we use: system, tools, and this turn-level one.
    if enable_cache and len(converse_messages) >= 3:
        # Walk backwards to find the last user message that is NOT the
        # final message (the final user message is the new turn — we want
        # to cache everything *before* it so subsequent requests benefit).
        for i in range(len(converse_messages) - 2, -1, -1):
            if converse_messages[i]["role"] == "user":
                converse_messages[i]["content"].append(
                    {"cachePoint": {"type": "default"}}
                )
                break

    # Build params
    params = {
        "modelId": body["model"],
        "messages": converse_messages,
    }

    if system_blocks:
        if enable_cache:
            system_blocks.append({"cachePoint": {"type": "default"}})
        params["system"] = system_blocks

    # Inference config
    #
    # OpenAI reasoning models on Converse (e.g. GPT-6 Astra) only accept
    # maxTokens here — they reject temperature, topP, and blank stop sequences.
    # Anthropic models accept the full set.
    openai_model = is_openai_model(body.get("model", ""))
    inference_config = {}
    if "max_tokens" in body:
        inference_config["maxTokens"] = body["max_tokens"]
    if "temperature" in body and not openai_model:
        inference_config["temperature"] = body["temperature"]
    if "top_p" in body and not openai_model:
        inference_config["topP"] = body["top_p"]
    if "stop" in body:
        stop = body["stop"]
        if isinstance(stop, str):
            stop = [stop]
        # Converse rejects blank stop sequences; drop empty entries.
        stop = [s for s in stop if isinstance(s, str) and s != ""]
        if stop:
            inference_config["stopSequences"] = stop
    if inference_config:
        params["inferenceConfig"] = inference_config

    # Tool config
    if "tools" in body:
        tools = []
        for tool in body["tools"]:
            if tool.get("type") == "function":
                fn = tool["function"]
                tool_spec = {
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "inputSchema": {"json": fn.get("parameters", {})},
                }
                tools.append({"toolSpec": tool_spec})
        if tools:
            if enable_cache:
                tools.append({"cachePoint": {"type": "default"}})
            params["toolConfig"] = {"tools": tools}

    # Converse API requires toolConfig whenever toolUse/toolResult blocks
    # appear in the message history, even if the current request doesn't
    # include a tools array.  Synthesize a minimal config from the history.
    if "toolConfig" not in params:
        seen_tool_names = set()
        for cm in converse_messages:
            for block in cm.get("content", []):
                if "toolUse" in block:
                    seen_tool_names.add(block["toolUse"].get("name", ""))
                if "toolResult" in block:
                    seen_tool_names.discard("")  # just in case
        if seen_tool_names:
            synth_tools = [
                {
                    "toolSpec": {
                        "name": name,
                        "description": "Tool from conversation history",
                        "inputSchema": {"json": {"type": "object"}},
                    }
                }
                for name in sorted(seen_tool_names)
                if name
            ]
            if enable_cache:
                synth_tools.append({"cachePoint": {"type": "default"}})
            params["toolConfig"] = {"tools": synth_tools}

    # Extended thinking / reasoning via additionalModelRequestFields
    additional_fields = {}
    # Check for reasoning/thinking configuration
    if body.get("reasoning_effort") or body.get("thinking"):
        if is_openai_model(body.get("model", "")):
            # OpenAI reasoning models (e.g. GPT-6 Astra) reject the Anthropic
            # "thinking"/"output_config" shapes on Converse and instead expect
            # reasoning.effort (the OpenAI Responses-style shape). Reasoning is
            # always on for these models; we only tune the effort level.
            additional_fields["reasoning"] = {
                "effort": _effort_from_request(body)
            }
        elif original_model in ADAPTIVE_THINKING_MODELS:
            # Newer Claude Opus (4.7+) reject the legacy "enabled" shape and
            # require adaptive thinking with output_config.effort.
            additional_fields["thinking"] = {"type": "adaptive"}
            additional_fields["output_config"] = {
                "effort": _effort_from_request(body)
            }
        else:
            thinking_config = body.get("thinking", {})
            budget = thinking_config.get("budget_tokens", 10000)
            additional_fields["thinking"] = {
                "type": "enabled",
                "budget_tokens": budget,
            }

    # Inject 1M context beta flag for models that require the extended context window.
    # Without this flag, Bedrock limits the context to 200K tokens even though the
    # model supports up to 1M. See:
    # https://aws.amazon.com/about-aws/whats-new/2026/2/claude-opus-4.6-available-amazon-bedrock/
    if original_model in CONTEXT_1M_MODELS:
        beta_list = additional_fields.get("anthropic_beta", [])
        beta_list.append("context-1m-2025-08-07")
        additional_fields["anthropic_beta"] = beta_list

    if additional_fields:
        params["additionalModelRequestFields"] = additional_fields

    return params


def _translate_content(content, total_image_count: int = 0) -> list[dict[str, Any]]:
    """Convert OpenAI message content to Converse content blocks."""
    if isinstance(content, str):
        return [{"text": content}] if content else [{"text": ""}]

    if isinstance(content, list):
        blocks = []
        for part in content:
            if isinstance(part, str):
                blocks.append({"text": part})
            elif isinstance(part, dict):
                part_type = part.get("type", "")
                if part_type == "text":
                    blocks.append({"text": part["text"]})
                    # Pass through client cache_control hints (Anthropic native format)
                    # by translating to Converse API cachePoint blocks
                    if part.get("cache_control"):
                        blocks.append({"cachePoint": {"type": "default"}})
                elif part_type == "image_url":
                    url_data = part.get("image_url", {}).get("url", "")
                    if url_data.startswith("data:"):
                        # data:image/png;base64,<data>
                        header, b64data = url_data.split(",", 1)
                        media_type = header.split(":")[1].split(";")[0]
                        # Map MIME to Converse format name
                        fmt = media_type.split("/")[-1]
                        if fmt == "jpg":
                            fmt = "jpeg"
                        raw_bytes = base64.b64decode(b64data)
                        # Resize if image exceeds Bedrock limits (size or dimensions)
                        raw_bytes, fmt = _maybe_resize_image(
                            raw_bytes, fmt, total_image_count
                        )
                        blocks.append(
                            {
                                "image": {
                                    "format": fmt,
                                    "source": {"bytes": raw_bytes},
                                }
                            }
                        )
                    else:
                        # URL reference — pass as text since Converse doesn't fetch URLs
                        blocks.append({"text": f"[Image URL: {url_data}]"})
        return blocks if blocks else [{"text": ""}]

    return [{"text": str(content)}] if content else [{"text": ""}]


def _build_usage(usage):
    """Build an OpenAI-compatible usage dict from Converse API usage, including cache metrics."""
    prompt_tok = usage.get("inputTokens", 0)
    completion_tok = usage.get("outputTokens", 0)
    cache_read = usage.get("cacheReadInputTokens", 0)
    cache_write = usage.get("cacheWriteInputTokens", 0)
    # Per the OpenAI API standard, prompt_tokens must be the TOTAL input token
    # count (non-cached + cached).  Bedrock reports inputTokens as only the
    # non-cached portion, so we add cacheReadInputTokens to match the standard.
    # Without this, clients that compute (prompt_tokens - cached_tokens) to
    # derive non-cached input cost will get a negative value when cached_tokens
    # exceeds the raw inputTokens, producing a negative "spent" price.
    total_prompt = prompt_tok + cache_read
    usage_obj = {
        "prompt_tokens": total_prompt,
        "completion_tokens": completion_tok,
        "total_tokens": total_prompt + completion_tok + cache_write,
    }
    if cache_read or cache_write:
        usage_obj["prompt_tokens_details"] = {
            "cached_tokens": cache_read,
        }
        usage_obj["cache_read_input_tokens"] = cache_read
        usage_obj["cache_creation_input_tokens"] = cache_write
    return usage_obj


def translate_converse_to_openai(response, model, request_id):
    """Convert a Bedrock Converse response to OpenAI chat-completion format."""
    output = response.get("output", {})
    message = output.get("message", {})
    content_blocks = message.get("content", [])
    usage = response.get("usage", {})
    stop_reason = response.get("stopReason", "end_turn")

    text_parts = []
    reasoning_parts = []
    tool_calls = []
    tool_idx = 0

    for block in content_blocks:
        if "text" in block:
            text_parts.append(block["text"])
        elif "reasoningContent" in block:
            rc = block["reasoningContent"]
            if "reasoningText" in rc:
                reasoning_parts.append(rc["reasoningText"]["text"])
        elif "toolUse" in block:
            tu = block["toolUse"]
            tool_calls.append(
                {
                    "index": tool_idx,
                    "id": tu.get("toolUseId", f"call_{tool_idx}"),
                    "type": "function",
                    "function": {
                        "name": tu.get("name", ""),
                        "arguments": json.dumps(tu.get("input", {})),
                    },
                }
            )
            tool_idx += 1

    finish_reason = _map_stop_reason(stop_reason)

    result_message = {
        "role": "assistant",
        "content": "\n".join(text_parts) if text_parts else None,
    }
    if reasoning_parts:
        result_message["reasoning_content"] = "\n".join(reasoning_parts)
    if tool_calls:
        result_message["tool_calls"] = tool_calls
        if finish_reason == "stop":
            finish_reason = "tool_calls"

    return {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": result_message,
                "finish_reason": finish_reason,
            }
        ],
        "usage": _build_usage(usage),
    }


def _map_stop_reason(stop_reason):
    """Map Converse stopReason to OpenAI finish_reason."""
    mapping = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
        "content_filtered": "content_filter",
    }
    return mapping.get(stop_reason, "stop")


async def handle_anthropic_non_streaming(body, request_id, original_model=None):
    """Call Converse API (non-streaming) in an executor thread."""
    loop = asyncio.get_event_loop()
    model = body["model"]
    # Prompt-cache hints (cachePoint blocks) are an Anthropic feature. OpenAI
    # models on Converse (e.g. GPT-6 Astra) reject cachePoint blocks, so only
    # inject them for Anthropic models.
    enable_cache = is_anthropic_model(model)
    params = translate_openai_to_converse(
        body, enable_cache=enable_cache, original_model=original_model
    )

    log.info(
        "Calling Converse API",
        extra={"request_id": request_id, "model": model},
    )

    try:
        client = get_bedrock_client()
        response = await loop.run_in_executor(
            _executor, lambda: client.converse(**params)
        )
        response_usage = response.get("usage", {})
        cache_read = response_usage.get("cacheReadInputTokens", 0)
        cache_write = response_usage.get("cacheWriteInputTokens", 0)
        log.info(
            "Converse API response",
            extra={
                "request_id": request_id,
                "model": model,
                "input_tokens": response_usage.get("inputTokens", 0),
                "output_tokens": response_usage.get("outputTokens", 0),
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
            },
        )
        result = translate_converse_to_openai(response, model, request_id)
        return web.json_response(result, headers={"X-Request-ID": request_id})
    except Exception as e:
        error_name = type(e).__name__
        error_str = str(e)
        is_validation = (
            "ValidationException" in error_name or "ValidationException" in error_str
        )

        if is_validation:
            log.warning(
                "Converse validation error",
                extra={
                    "request_id": request_id,
                    "error": error_str,
                    "type": error_name,
                },
            )
            msg = error_str
            if "ConverseStream operation: " in msg:
                msg = msg.split("ConverseStream operation: ")[-1]
            elif "Converse operation: " in msg:
                msg = msg.split("Converse operation: ")[-1]
            return web.json_response(
                {
                    "error": {
                        "message": msg,
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
                status=400,
                headers={"X-Request-ID": request_id},
            )
        else:
            log.exception(
                "Converse API call failed",
                extra={
                    "request_id": request_id,
                    "error": error_str,
                    "type": error_name,
                },
            )
            return web.json_response(
                {
                    "error": {
                        "message": "An internal error occurred while processing the request.",
                        "type": "server_error",
                        "code": "bedrock_error",
                    }
                },
                status=502,
                headers={"X-Request-ID": request_id},
            )


async def handle_anthropic_streaming(body, request_id, request, original_model=None):
    """Call ConverseStream API, translate events to OpenAI SSE format."""
    model = body["model"]
    # cachePoint blocks are Anthropic-only; OpenAI models reject them.
    enable_cache = is_anthropic_model(model)
    params = translate_openai_to_converse(
        body, enable_cache=enable_cache, original_model=original_model
    )

    log.info(
        "Calling ConverseStream API",
        extra={"request_id": request_id, "model": model},
    )

    response = web.StreamResponse(
        status=200,
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Request-ID": request_id,
        },
    )
    await response.prepare(request)

    # Send SSE keepalive comments while waiting for Bedrock to respond.
    # Corporate proxies and client HTTP stacks can kill connections that
    # appear idle during the (potentially long) time-to-first-token,
    # especially with large-context Opus requests.
    keepalive_task = asyncio.create_task(
        _sse_keepalive(response, interval=15, request_id=request_id)
    )

    # Track stream diagnostics for observability
    stream_start_time = time.time()
    first_token_time = None
    stream_started = False

    try:
        loop = asyncio.get_event_loop()
        client = get_bedrock_client()
        stream_response = await loop.run_in_executor(
            _executor, lambda: client.converse_stream(**params)
        )
        stream = stream_response.get("stream")
        if not stream:
            keepalive_task.cancel()
            await _write_sse(response, "[DONE]")
            await response.write_eof()
            return response

        tool_idx = -1

        async for event in _iter_stream_events(stream):
            # Cancel keepalive and record time-to-first-token on first event
            if not keepalive_task.cancelled():
                keepalive_task.cancel()
                first_token_time = time.time()
                ttft_ms = int((first_token_time - stream_start_time) * 1000)
                stream_started = True
                log.info(
                    "Stream first event",
                    extra={
                        "request_id": request_id,
                        "model": model,
                        "time_to_first_token_ms": ttft_ms,
                    },
                )
            if "messageStart" in event:
                chunk = _make_sse_chunk(
                    request_id,
                    model,
                    delta={"role": "assistant", "content": ""},
                )
                await _write_sse(response, json.dumps(chunk))

            elif "contentBlockStart" in event:
                start = event["contentBlockStart"].get("start", {})
                if "toolUse" in start:
                    tool_idx += 1
                    tu = start["toolUse"]
                    chunk = _make_sse_chunk(
                        request_id,
                        model,
                        delta={
                            "tool_calls": [
                                {
                                    "index": tool_idx,
                                    "id": tu.get("toolUseId", ""),
                                    "type": "function",
                                    "function": {
                                        "name": tu.get("name", ""),
                                        "arguments": "",
                                    },
                                }
                            ]
                        },
                    )
                    await _write_sse(response, json.dumps(chunk))

            elif "contentBlockDelta" in event:
                delta_block = event["contentBlockDelta"].get("delta", {})

                if "text" in delta_block:
                    chunk = _make_sse_chunk(
                        request_id,
                        model,
                        delta={"content": delta_block["text"]},
                    )
                    await _write_sse(response, json.dumps(chunk))

                elif "reasoningContent" in delta_block:
                    rc = delta_block["reasoningContent"]
                    text = rc.get("text", "")
                    if text:
                        chunk = _make_sse_chunk(
                            request_id,
                            model,
                            delta={"reasoning_content": text},
                        )
                        await _write_sse(response, json.dumps(chunk))

                elif "toolUse" in delta_block:
                    input_str = delta_block["toolUse"].get("input", "")
                    if input_str:
                        chunk = _make_sse_chunk(
                            request_id,
                            model,
                            delta={
                                "tool_calls": [
                                    {
                                        "index": tool_idx,
                                        "function": {"arguments": input_str},
                                    }
                                ]
                            },
                        )
                        await _write_sse(response, json.dumps(chunk))

            elif "messageStop" in event:
                stop_reason = event["messageStop"].get("stopReason", "end_turn")
                finish = _map_stop_reason(stop_reason)
                chunk = _make_sse_chunk(
                    request_id, model, delta={}, finish_reason=finish
                )
                await _write_sse(response, json.dumps(chunk))

            elif "metadata" in event:
                # Stream complete — extract and emit usage info
                meta_usage = event["metadata"].get("usage", {})
                if meta_usage:
                    usage_data = _build_usage(meta_usage)
                    usage_chunk = _make_sse_chunk(
                        request_id,
                        model,
                        delta={},
                        usage=usage_data,
                    )
                    await _write_sse(response, json.dumps(usage_chunk))
                    cache_read = meta_usage.get("cacheReadInputTokens", 0)
                    cache_write = meta_usage.get("cacheWriteInputTokens", 0)
                    log.info(
                        "Stream usage emitted",
                        extra={
                            "request_id": request_id,
                            "model": model,
                            "prompt_tokens": usage_data["prompt_tokens"],
                            "completion_tokens": usage_data["completion_tokens"],
                            "total_tokens": usage_data["total_tokens"],
                            "cache_read_tokens": cache_read,
                            "cache_write_tokens": cache_write,
                            "user_sub": request.get("user_sub", ""),
                            "user_email": request.get("user_email", ""),
                        },
                    )

        await _write_sse(response, "[DONE]")
        await response.write_eof()
        return response

    except (ConnectionResetError, ClientConnectionResetError) as e:
        # Client disconnected — normal when users cancel or proxies time out.
        # Log at WARNING, not ERROR, since this is not a server fault.
        keepalive_task.cancel()
        elapsed_ms = int((time.time() - stream_start_time) * 1000)
        ttft_ms = (
            int((first_token_time - stream_start_time) * 1000)
            if first_token_time
            else None
        )
        log.warning(
            "Client disconnected during stream",
            extra={
                "request_id": request_id,
                "error": str(e),
                "type": type(e).__name__,
                "stream_started": stream_started,
                "elapsed_ms": elapsed_ms,
                "time_to_first_token_ms": ttft_ms,
            },
        )
        return response

    except Exception as e:
        keepalive_task.cancel()
        error_name = type(e).__name__
        error_str = str(e)

        # Detect Bedrock ValidationException (e.g. prompt too long)
        is_validation = (
            "ValidationException" in error_name or "ValidationException" in error_str
        )
        if is_validation:
            log.warning(
                "ConverseStream validation error",
                extra={
                    "request_id": request_id,
                    "error": error_str,
                    "type": error_name,
                },
            )
        else:
            log.exception(
                "ConverseStream failed",
                extra={
                    "request_id": request_id,
                    "error": error_str,
                    "type": error_name,
                },
            )

        # Build an error message that gives the client actionable info.
        # For ValidationException (prompt too long, etc.) pass through the
        # Bedrock error so opencode can react (e.g. trigger compaction).
        if is_validation:
            # Extract the core message from botocore's verbose string
            # e.g. "An error occurred (ValidationException) when calling the
            #        ConverseStream operation: The model returned the following
            #        errors: prompt is too long: 203265 tokens > 200000 maximum"
            msg = error_str
            if ": " in msg:
                # Take everything after the last colon-space from botocore
                msg = (
                    msg.split("ConverseStream operation: ")[-1]
                    if "ConverseStream operation: " in msg
                    else msg
                )
            error_type = "invalid_request_error"
            error_code = "context_length_exceeded"
        else:
            msg = "An internal error occurred while processing the stream."
            error_type = "server_error"
            error_code = "bedrock_error"

        # Try to send error as SSE if stream is already started
        try:
            error_chunk = {
                "error": {
                    "message": msg,
                    "type": error_type,
                    "code": error_code,
                }
            }
            await _write_sse(response, json.dumps(error_chunk))
            await _write_sse(response, "[DONE]")
            await response.write_eof()
        except Exception:
            pass
        return response


async def _sse_keepalive(response, interval=15, request_id=None):
    """Send SSE comment pings to keep the connection alive through proxies.

    SSE comments (lines starting with ':') are ignored by conformant clients
    but keep TCP connections alive through corporate proxies, NAT gateways,
    and load balancers that would otherwise kill idle-looking connections.
    Runs until cancelled — the caller should cancel this task once real
    stream data starts flowing.
    """
    try:
        while True:
            await asyncio.sleep(interval)
            await response.write(b":ping\n\n")
    except asyncio.CancelledError:
        pass
    except (ConnectionResetError, ClientConnectionResetError):
        # Client already gone — nothing to do
        pass
    except Exception:
        # Don't let keepalive failures crash anything
        pass


async def _iter_stream_events(stream):
    """Async generator wrapping boto3's synchronous EventStream iterator."""
    loop = asyncio.get_event_loop()
    iterator = iter(stream)
    while True:
        try:
            event = await loop.run_in_executor(_executor, lambda: next(iterator, None))
            if event is None:
                break
            yield event
        except StopIteration:
            break


async def _write_sse(response, data):
    """Write a single SSE frame."""
    await response.write(f"data: {data}\n\n".encode("utf-8"))


def _make_sse_chunk(request_id, model, delta, finish_reason=None, usage=None):
    """Build an OpenAI-compatible streaming chunk."""
    choice = {"index": 0, "delta": delta}
    if finish_reason:
        choice["finish_reason"] = finish_reason
    chunk = {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [choice],
    }
    if usage is not None:
        chunk["usage"] = usage
    return chunk


# ---------------------------------------------------------------------------
# API Key Authentication
# ---------------------------------------------------------------------------

API_KEY_PREFIX = "oc_"
MAX_KEYS_PER_USER = 10
DEFAULT_EXPIRY_DAYS = 90
MIN_EXPIRY_DAYS = 1
MAX_EXPIRY_DAYS = 365
API_KEYS_TABLE_NAME = os.environ.get("API_KEYS_TABLE_NAME", "")

_dynamodb_table = None


def hash_api_key(key):
    """SHA-256 hash of an API key (hex digest)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_api_key():
    """Generate a new API key: oc_<43-char base64url random>."""
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def decode_jwt_payload(token):
    """Decode JWT payload without signature verification (ALB already validated)."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload = parts[1]
    # Add padding
    padding = 4 - len(payload) % 4
    if padding != 4:
        payload += "=" * padding
    try:
        decoded = base64.urlsafe_b64decode(payload)
        return json.loads(decoded)
    except Exception:
        return None


def get_dynamodb_table():
    """Lazy-init a DynamoDB Table resource."""
    global _dynamodb_table
    if _dynamodb_table is None:
        if not API_KEYS_TABLE_NAME:
            raise RuntimeError("API_KEYS_TABLE_NAME not configured")
        region = os.environ.get("AWS_REGION", "us-east-1")
        dynamodb = boto3.resource("dynamodb", region_name=region)
        _dynamodb_table = dynamodb.Table(API_KEYS_TABLE_NAME)  # type: ignore[attr-defined]
        log.info(
            "Initialized DynamoDB table",
            extra={"table": API_KEYS_TABLE_NAME, "region": region},
        )
    return _dynamodb_table


# In-memory cache for validated API keys: {key_hash: {user_sub, user_email, expires_at_cache}}
_api_key_cache = {}
_API_KEY_CACHE_TTL = 300  # 5 minutes


@web.middleware
async def api_key_auth_middleware(request, handler):
    """Validate X-API-Key header for non-JWT requests."""
    path = request.path

    # Skip health checks, management endpoints, and update endpoints
    if (
        path in ("/health", "/ready")
        or path.startswith("/health/")
        or path.startswith("/v1/api-keys")
        or path.startswith("/v1/update/")
    ):
        return await handler(request)

    # Skip if Authorization header present (JWT path — already validated by ALB)
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        # Decode JWT to extract user identity for logging
        claims = decode_jwt_payload(auth_header[7:])
        if claims:
            request["auth_source"] = "jwt"
            request["user_sub"] = claims.get("sub", "")
            request["user_email"] = claims.get("email", "")
        return await handler(request)

    # Check for API key
    api_key = request.headers.get("X-API-Key", "")
    if not api_key or not api_key.startswith(API_KEY_PREFIX):
        return web.json_response(
            {
                "error": {
                    "message": "Authentication required",
                    "type": "auth_error",
                    "code": "missing_credentials",
                }
            },
            status=401,
        )

    key_hash = hash_api_key(api_key)
    now = time.time()

    # Check in-memory cache first
    cached = _api_key_cache.get(key_hash)
    if cached and now < cached["cache_expires"]:
        request["auth_source"] = "api_key"
        request["user_sub"] = cached["user_sub"]
        request["user_email"] = cached["user_email"]
        # Fire-and-forget last_used_at update
        asyncio.get_event_loop().run_in_executor(_executor, _update_last_used, key_hash)
        return await handler(request)

    # Validate against DynamoDB
    loop = asyncio.get_event_loop()
    try:
        item = await loop.run_in_executor(_executor, _lookup_api_key, key_hash)
    except Exception as e:
        log.error("DynamoDB lookup failed", extra={"error": str(e)})
        return web.json_response(
            {
                "error": {
                    "message": "Internal authentication error",
                    "type": "auth_error",
                    "code": "internal_error",
                }
            },
            status=500,
        )

    if not item:
        return web.json_response(
            {
                "error": {
                    "message": "Invalid API key",
                    "type": "auth_error",
                    "code": "invalid_api_key",
                }
            },
            status=401,
        )

    # Check status
    if item.get("status") != "active":
        return web.json_response(
            {
                "error": {
                    "message": "API key has been revoked",
                    "type": "auth_error",
                    "code": "revoked_api_key",
                }
            },
            status=401,
        )

    # Check expiry
    expires_at = item.get("expires_at", "")
    if expires_at and datetime.fromisoformat(expires_at) < datetime.now(timezone.utc):
        return web.json_response(
            {
                "error": {
                    "message": "API key has expired",
                    "type": "auth_error",
                    "code": "expired_api_key",
                }
            },
            status=401,
        )

    # Cache the validated key
    _api_key_cache[key_hash] = {
        "user_sub": item["user_sub"],
        "user_email": item.get("user_email", ""),
        "cache_expires": now + _API_KEY_CACHE_TTL,
    }

    request["auth_source"] = "api_key"
    request["user_sub"] = item["user_sub"]
    request["user_email"] = item.get("user_email", "")

    # Fire-and-forget last_used_at update
    asyncio.get_event_loop().run_in_executor(_executor, _update_last_used, key_hash)

    return await handler(request)


def _lookup_api_key(key_hash):
    """Synchronous DynamoDB get_item (runs in executor)."""
    table = get_dynamodb_table()
    resp = table.get_item(Key={"key_hash": key_hash})
    return resp.get("Item")


def _update_last_used(key_hash):
    """Synchronous fire-and-forget update of last_used_at."""
    try:
        table = get_dynamodb_table()
        table.update_item(
            Key={"key_hash": key_hash},
            UpdateExpression="SET last_used_at = :now",
            ExpressionAttributeValues={":now": datetime.now(timezone.utc).isoformat()},
        )
    except Exception as e:
        log.warning("Failed to update last_used_at", extra={"error": str(e)})


# ---------------------------------------------------------------------------
# API Key Management Endpoints (JWT-protected)
# ---------------------------------------------------------------------------


def _extract_jwt_identity(request):
    """Extract user identity from JWT Bearer token (ALB already validated)."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, None
    claims = decode_jwt_payload(auth_header[7:])
    if not claims:
        return None, None
    return claims.get("sub"), claims.get("email", "")


async def create_api_key(request):
    """POST /v1/api-keys — create a new API key."""
    request_id = request.get("request_id", str(uuid.uuid4()))
    user_sub, user_email = _extract_jwt_identity(request)
    if not user_sub:
        return web.json_response(
            {"error": "Authentication required"},
            status=401,
            headers={"X-Request-ID": request_id},
        )

    try:
        body = await request.json()
    except (json.JSONDecodeError, Exception):
        body = {}

    description = body.get("description", "")
    expires_in_days = body.get("expires_in_days", DEFAULT_EXPIRY_DAYS)

    # Validate expiry
    try:
        expires_in_days = int(expires_in_days)
    except (ValueError, TypeError):
        expires_in_days = DEFAULT_EXPIRY_DAYS
    if expires_in_days < MIN_EXPIRY_DAYS or expires_in_days > MAX_EXPIRY_DAYS:
        return web.json_response(
            {
                "error": f"expires_in_days must be between {MIN_EXPIRY_DAYS} and {MAX_EXPIRY_DAYS}"
            },
            status=400,
            headers={"X-Request-ID": request_id},
        )

    # Check max keys per user
    loop = asyncio.get_event_loop()
    try:
        existing_keys = await loop.run_in_executor(_executor, _list_user_keys, user_sub)
    except Exception as e:
        log.error(
            "Failed to list user keys",
            extra={"error": str(e), "request_id": request_id},
        )
        return web.json_response(
            {"error": "Internal error"},
            status=500,
            headers={"X-Request-ID": request_id},
        )

    active_keys = [k for k in existing_keys if k.get("status") == "active"]
    if len(active_keys) >= MAX_KEYS_PER_USER:
        return web.json_response(
            {"error": f"Maximum of {MAX_KEYS_PER_USER} active API keys per user"},
            status=409,
            headers={"X-Request-ID": request_id},
        )

    # Generate key
    raw_key = generate_api_key()
    key_hash = hash_api_key(raw_key)
    key_prefix = raw_key[:10]  # "oc_" + first 7 chars of random part
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(days=expires_in_days)
    # TTL: 30 days after expiry for DynamoDB auto-cleanup
    ttl_value = int(expires_at.timestamp()) + (30 * 86400)

    item = {
        "key_hash": key_hash,
        "key_prefix": key_prefix,
        "user_sub": user_sub,
        "user_email": user_email,
        "description": description,
        "status": "active",
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "ttl": ttl_value,
    }

    try:
        await loop.run_in_executor(_executor, _put_api_key, item)
    except Exception as e:
        log.error(
            "Failed to create API key",
            extra={"error": str(e), "request_id": request_id},
        )
        return web.json_response(
            {"error": "Failed to create API key"},
            status=500,
            headers={"X-Request-ID": request_id},
        )

    log.info(
        "API key created",
        extra={
            "request_id": request_id,
            "user_sub": user_sub,
            "key_prefix": key_prefix,
        },
    )

    return web.json_response(
        {
            "key": raw_key,
            "key_prefix": key_prefix,
            "description": description,
            "status": "active",
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
        },
        status=201,
        headers={"X-Request-ID": request_id},
    )


async def list_api_keys(request):
    """GET /v1/api-keys — list user's API keys (never returns full key)."""
    request_id = request.get("request_id", str(uuid.uuid4()))
    user_sub, _ = _extract_jwt_identity(request)
    if not user_sub:
        return web.json_response(
            {"error": "Authentication required"},
            status=401,
            headers={"X-Request-ID": request_id},
        )

    loop = asyncio.get_event_loop()
    try:
        items = await loop.run_in_executor(_executor, _list_user_keys, user_sub)
    except Exception as e:
        log.error(
            "Failed to list API keys", extra={"error": str(e), "request_id": request_id}
        )
        return web.json_response(
            {"error": "Internal error"},
            status=500,
            headers={"X-Request-ID": request_id},
        )

    keys = []
    for item in items:
        keys.append(
            {
                "key_prefix": item.get("key_prefix", ""),
                "description": item.get("description", ""),
                "status": item.get("status", ""),
                "created_at": item.get("created_at", ""),
                "expires_at": item.get("expires_at", ""),
                "last_used_at": item.get("last_used_at", None),
            }
        )

    return web.json_response(
        {"keys": keys},
        headers={"X-Request-ID": request_id},
    )


async def revoke_api_key(request):
    """DELETE /v1/api-keys/{key_prefix} — revoke a key."""
    request_id = request.get("request_id", str(uuid.uuid4()))
    user_sub, _ = _extract_jwt_identity(request)
    if not user_sub:
        return web.json_response(
            {"error": "Authentication required"},
            status=401,
            headers={"X-Request-ID": request_id},
        )

    key_prefix = request.match_info.get("key_prefix", "")
    if not key_prefix:
        return web.json_response(
            {"error": "key_prefix is required"},
            status=400,
            headers={"X-Request-ID": request_id},
        )

    # Find the key by prefix in user's keys
    loop = asyncio.get_event_loop()
    try:
        items = await loop.run_in_executor(_executor, _list_user_keys, user_sub)
    except Exception as e:
        log.error(
            "Failed to list keys for revocation",
            extra={"error": str(e), "request_id": request_id},
        )
        return web.json_response(
            {"error": "Internal error"},
            status=500,
            headers={"X-Request-ID": request_id},
        )

    target = None
    for item in items:
        if item.get("key_prefix") == key_prefix:
            target = item
            break

    if not target:
        return web.json_response(
            {"error": "API key not found"},
            status=404,
            headers={"X-Request-ID": request_id},
        )

    if target.get("status") == "revoked":
        return web.json_response(
            {"error": "API key already revoked"},
            status=409,
            headers={"X-Request-ID": request_id},
        )

    # Revoke with condition on user_sub to prevent cross-user revocation
    try:
        await loop.run_in_executor(
            _executor, _revoke_api_key, target["key_hash"], user_sub
        )
    except Exception as e:
        log.error(
            "Failed to revoke API key",
            extra={"error": str(e), "request_id": request_id},
        )
        return web.json_response(
            {"error": "Failed to revoke API key"},
            status=500,
            headers={"X-Request-ID": request_id},
        )

    # Invalidate cache
    _api_key_cache.pop(target["key_hash"], None)

    log.info(
        "API key revoked",
        extra={
            "request_id": request_id,
            "user_sub": user_sub,
            "key_prefix": key_prefix,
        },
    )

    return web.json_response(
        {"status": "revoked", "key_prefix": key_prefix},
        headers={"X-Request-ID": request_id},
    )


def _put_api_key(item):
    """Synchronous DynamoDB put_item (runs in executor)."""
    table = get_dynamodb_table()
    table.put_item(Item=item)


def _list_user_keys(user_sub):
    """Synchronous DynamoDB query on user-sub-index (runs in executor)."""
    table = get_dynamodb_table()
    resp = table.query(
        IndexName="user-sub-index",
        KeyConditionExpression="user_sub = :sub",
        ExpressionAttributeValues={":sub": user_sub},
    )
    return resp.get("Items", [])


def _revoke_api_key(key_hash, user_sub):
    """Synchronous DynamoDB update to revoke key (runs in executor)."""
    table = get_dynamodb_table()
    now = datetime.now(timezone.utc).isoformat()
    table.update_item(
        Key={"key_hash": key_hash},
        UpdateExpression="SET #s = :revoked, revoked_at = :now",
        ConditionExpression="user_sub = :sub",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={
            ":revoked": "revoked",
            ":now": now,
            ":sub": user_sub,
        },
    )


# Health check endpoints
async def health(request):
    """Basic health check for ALB."""
    return web.json_response(
        {
            "status": "healthy",
            "service": "bedrock-router",
            "version": SERVICE_VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
    )


async def ready(request: web.Request) -> web.Response:
    """Deep health check - validates token can be generated."""
    try:
        # Try to get a token to ensure IAM permissions are working
        token = get_token()
        if token:
            return web.json_response(
                {
                    "status": "ready",
                    "service": "bedrock-router",
                    "version": SERVICE_VERSION,
                    "token_status": "valid",
                    "timestamp": datetime.now(timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z"),
                }
            )
        return web.json_response(
            {"status": "not_ready", "error": "Token generation returned empty"},
            status=503,
        )
    except Exception as e:
        log.error("Readiness check failed", extra={"error": str(e)})
        return web.json_response(
            {"status": "not_ready", "error": "Token generation failed"}, status=503
        )


async def models(request):
    """List available models."""
    data = [
        {"id": k, "object": "model", "owned_by": "bedrock"} for k in get_model_map()
    ]
    return web.json_response({"object": "list", "data": data})


@web.middleware
async def request_logging_middleware(request, handler):
    """Add request ID and log all requests."""
    # Skip logging for health check endpoints to reduce log noise
    path = request.path
    if path in ("/health", "/ready") or path.startswith("/health/"):
        request["request_id"] = request.headers.get("X-Request-ID", str(uuid.uuid4()))
        response = await handler(request)
        response.headers["X-Request-ID"] = request["request_id"]
        return response

    request_id = request.headers.get("X-Request-ID", str(uuid.uuid4()))
    request["request_id"] = request_id

    start_time = time.time()

    log.info(
        "Request started",
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": request.path,
            "user_agent": request.headers.get("User-Agent", "unknown"),
            "client_version": request.headers.get("X-Client-Version", ""),
            "auth_source": request.get("auth_source", ""),
            "user_sub": request.get("user_sub", ""),
            "user_email": request.get("user_email", ""),
        },
    )

    try:
        response = await handler(request)
        duration_ms = int((time.time() - start_time) * 1000)

        log.info(
            "Request completed",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.path,
                "status": response.status,
                "duration_ms": duration_ms,
                "auth_source": request.get("auth_source", ""),
                "user_sub": request.get("user_sub", ""),
                "user_email": request.get("user_email", ""),
            },
        )

        # Add request ID to response headers
        response.headers["X-Request-ID"] = request_id
        return response

    except Exception as e:
        duration_ms = int((time.time() - start_time) * 1000)
        log.error(
            "Request failed",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.path,
                "error": str(e),
                "duration_ms": duration_ms,
                "auth_source": request.get("auth_source", ""),
                "user_sub": request.get("user_sub", ""),
                "user_email": request.get("user_email", ""),
            },
        )
        raise


async def chat_completions(request):
    """Handle chat completion requests — routes to Converse API or Mantle proxy."""
    request_id = request.get("request_id", str(uuid.uuid4()))

    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"error": "Invalid JSON in request body"}, status=400)

    model_map = get_model_map()
    requested = body.get("model", "")

    # Map model name if needed
    if requested in model_map:
        body["model"] = model_map[requested]
        log.info(
            "Model mapped",
            extra={
                "request_id": request_id,
                "requested_model": requested,
                "mapped_model": body["model"],
            },
        )

    mapped_model = body.get("model", "")

    log.info(
        "Routing decision",
        extra={
            "request_id": request_id,
            "requested_model": requested,
            "mapped_model": mapped_model,
            "route": "converse" if is_converse_model(mapped_model) else "mantle",
        },
    )

    # ---- Anthropic + OpenAI models → Bedrock Converse API ----
    if is_converse_model(mapped_model):
        is_stream = body.get("stream", False)
        log.info(
            "Routing to Converse API",
            extra={
                "request_id": request_id,
                "model": mapped_model,
                "stream": is_stream,
            },
        )
        if is_stream:
            return await handle_anthropic_streaming(
                body, request_id, request, original_model=requested
            )
        else:
            return await handle_anthropic_non_streaming(
                body, request_id, original_model=requested
            )

    # ---- All other models → Mantle proxy (unchanged) ----

    # Get authentication token
    try:
        token = get_token()
    except Exception as e:
        log.error(
            "Failed to get Bedrock token",
            extra={"request_id": request_id, "error": str(e)},
        )
        return web.json_response({"error": "Authentication failed"}, status=500)

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Request-ID": request_id,
    }
    target = f"{MANTLE_URL}/v1/chat/completions"
    is_stream = body.get("stream", False)

    log.info(
        "Forwarding to Bedrock Mantle",
        extra={
            "request_id": request_id,
            "model": body.get("model"),
            "stream": is_stream,
            "user_sub": request.get("user_sub", ""),
            "user_email": request.get("user_email", ""),
        },
    )

    timeout = aiohttp.ClientTimeout(total=600)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.post(target, json=body, headers=headers) as resp:
                if not is_stream:
                    data = await resp.read()
                    # Log whether Mantle response includes usage data
                    try:
                        resp_json = json.loads(data)
                        mantle_usage = resp_json.get("usage")
                        log.info(
                            "Mantle non-streaming response",
                            extra={
                                "request_id": request_id,
                                "status": resp.status,
                                "has_usage": mantle_usage is not None,
                                "usage": mantle_usage,
                                "user_sub": request.get("user_sub", ""),
                                "user_email": request.get("user_email", ""),
                            },
                        )
                    except (json.JSONDecodeError, Exception):
                        log.warning(
                            "Mantle response not JSON-parseable",
                            extra={
                                "request_id": request_id,
                                "status": resp.status,
                            },
                        )
                    return web.Response(
                        body=data,
                        status=resp.status,
                        content_type=resp.content_type,
                        headers={"X-Request-ID": request_id},
                    )

                # Streaming response
                response = web.StreamResponse(
                    status=resp.status,
                    headers={
                        "Content-Type": "text/event-stream",
                        "Cache-Control": "no-cache",
                        "X-Request-ID": request_id,
                    },
                )
                await response.prepare(request)

                last_data_line = None
                async for chunk in resp.content.iter_any():
                    # Track last SSE data line for usage diagnostics
                    chunk_str = chunk.decode("utf-8", errors="replace")
                    for line in chunk_str.split("\n"):
                        if line.startswith("data: ") and line != "data: [DONE]":
                            last_data_line = line[6:]
                    await response.write(chunk)

                # Log whether the final SSE chunk from Mantle contained usage
                if last_data_line:
                    try:
                        last_chunk_json = json.loads(last_data_line)
                        mantle_stream_usage = last_chunk_json.get("usage")
                        log.info(
                            "Mantle streaming complete",
                            extra={
                                "request_id": request_id,
                                "has_usage": mantle_stream_usage is not None,
                                "usage": mantle_stream_usage,
                                "user_sub": request.get("user_sub", ""),
                                "user_email": request.get("user_email", ""),
                            },
                        )
                    except (json.JSONDecodeError, Exception):
                        pass

                await response.write_eof()
                return response

        except aiohttp.ClientError as e:
            log.error(
                "Bedrock Mantle request failed",
                extra={"request_id": request_id, "error": str(e)},
            )
            return web.json_response(
                {"error": "Upstream service unavailable"}, status=502
            )


# Graceful shutdown handling
async def on_shutdown(app):
    """Handle graceful shutdown."""
    log.info("Shutting down gracefully...")
    _executor.shutdown(wait=False)


def setup_signal_handlers(app):
    """Setup signal handlers for graceful shutdown."""

    def signal_handler(sig):
        log.info(f"Received signal {sig.name}")
        asyncio.create_task(app.shutdown())

    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_event_loop().add_signal_handler(
            sig, lambda s=sig: signal_handler(s)
        )


# ---------------------------------------------------------------------------
# Update management endpoints
# ---------------------------------------------------------------------------


async def update_download_url(request):
    """Return a presigned S3 URL for the installer zip."""
    if not DISTRIBUTION_BUCKET:
        return web.json_response(
            {
                "error": {
                    "message": "Distribution bucket not configured",
                    "type": "server_error",
                }
            },
            status=500,
        )

    loop = asyncio.get_event_loop()
    try:

        def _generate():
            s3 = boto3.client("s3", config=BotoConfig(signature_version="s3v4"))

            def _url(key):
                return s3.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": DISTRIBUTION_BUCKET, "Key": key},
                    ExpiresIn=3600,
                )

            # The client checks the zip against the hash in the signed release
            # manifest (GET /v1/update/release) before extracting it.
            return _url("downloads/opencode-installer.zip")

        url = await loop.run_in_executor(_executor, _generate)
        return web.json_response({"download_url": url, "expires_in": 3600})
    except Exception as e:
        log.error("Failed to generate download URL", extra={"error": str(e)})
        return web.json_response(
            {
                "error": {
                    "message": "Failed to generate download URL",
                    "type": "server_error",
                }
            },
            status=500,
        )


async def update_config(request: web.Request) -> web.Response:
    """Return the config patch for clients to apply."""
    if not DISTRIBUTION_BUCKET:
        return web.json_response(
            {
                "error": {
                    "message": "Distribution bucket not configured",
                    "type": "server_error",
                }
            },
            status=500,
        )

    loop = asyncio.get_event_loop()
    try:

        def _fetch():
            s3 = boto3.client("s3", config=BotoConfig(signature_version="s3v4"))
            resp = s3.get_object(
                Bucket=DISTRIBUTION_BUCKET, Key="downloads/config-patch.json"
            )
            return resp["Body"].read().decode("utf-8")

        body = await loop.run_in_executor(_executor, _fetch)
        return web.Response(text=body, content_type="application/json")
    except Exception as e:
        error_str = str(e)
        if "NoSuchKey" in error_str:
            return web.json_response(
                {
                    "error": {
                        "message": "No config patch published yet",
                        "type": "not_found",
                    }
                },
                status=404,
            )
        log.error("Failed to fetch config patch", extra={"error": error_str})
        return web.json_response(
            {
                "error": {
                    "message": "Failed to fetch config patch",
                    "type": "server_error",
                }
            },
            status=500,
        )


async def update_release(request: web.Request) -> web.Response:
    """Return the signed release manifest and its detached signature.

    release.json binds the latest version to the SHA-256 of the installer zip
    and config patch. Clients verify the Ed25519 signature with their compiled-in
    public keys before trusting any of it. Both objects are returned verbatim:
    the signature covers the exact manifest bytes.
    """
    if not DISTRIBUTION_BUCKET:
        return web.json_response(
            {"error": {"message": "Distribution bucket not configured", "type": "server_error"}},
            status=500,
        )

    loop = asyncio.get_event_loop()
    try:

        def _fetch():
            s3 = boto3.client("s3", config=BotoConfig(signature_version="s3v4"))

            def _get(key):
                return s3.get_object(Bucket=DISTRIBUTION_BUCKET, Key=key)["Body"].read().decode("utf-8")

            return _get("downloads/release.json"), _get("downloads/release.json.sig")

        manifest, signature = await loop.run_in_executor(_executor, _fetch)
        return web.json_response({"manifest": manifest, "signature": signature.strip()})
    except Exception as e:
        if "NoSuchKey" in str(e):
            return web.json_response(
                {"error": {"message": "No signed release published yet", "type": "not_found"}},
                status=404,
            )
        log.error("Failed to fetch release manifest", extra={"error": str(e)})
        return web.json_response(
            {"error": {"message": "Failed to fetch release manifest", "type": "server_error"}},
            status=500,
        )


# Create application
app = web.Application(
    client_max_size=50
    * 1024
    * 1024,  # 50 MB — allow large payloads (e.g. Playwright screenshots); Bedrock enforces its own per-image limits
    middlewares=[
        version_gate_middleware,
        api_key_auth_middleware,
        request_logging_middleware,
    ],
)
app.router.add_get("/health", health)
app.router.add_get("/ready", ready)
app.router.add_get("/v1/models", models)
app.router.add_post("/v1/chat/completions", chat_completions)
# API key management endpoints (JWT-protected via ALB rule)
app.router.add_post("/v1/api-keys", create_api_key)
app.router.add_get("/v1/api-keys", list_api_keys)
app.router.add_delete("/v1/api-keys/{key_prefix}", revoke_api_key)
# Update management endpoints (JWT-protected via ALB rule)
app.router.add_get("/v1/update/download-url", update_download_url)
app.router.add_get("/v1/update/release", update_release)
app.router.add_get("/v1/update/config", update_config)
app.on_shutdown.append(on_shutdown)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    log.info(
        "Starting Bedrock router",
        extra={"port": port, "mantle_url": MANTLE_URL, "version": SERVICE_VERSION},
    )

    web.run_app(
        app,
        host="0.0.0.0",
        port=port,
        print=None,
        access_log=None,  # We handle logging via middleware
        # Keep idle connections alive longer than the ALB idle timeout (900s)
        # to prevent race conditions where the ALB sends a request on a
        # connection that aiohttp is already closing (default is only 75s).
        keepalive_timeout=960,
    )
