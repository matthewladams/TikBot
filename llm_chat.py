import asyncio
from datetime import datetime
import logging
import os
import random
import re
import weakref

import aiohttp

logger = logging.getLogger(__name__)

DEFAULT_SYSTEM_PROMPT = (
    "You are TikBot, a helpful, friendly, and concise Discord assistant."
)
DEFAULT_MAX_HISTORY = 20
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_COMPRESSION_TIMEOUT_SECONDS = 15.0
DISCORD_MESSAGE_LIMIT = 2000
RESET_COMMANDS = {"!reset", "!clear", "/reset", "/clear"}
_FALSE_ENV_VALUES = {"0", "false", "no", "off"}

_THINK_BLOCK_RE = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL)
_loop_user_locks = weakref.WeakKeyDictionary()


class LLMChatError(Exception):
    """User-safe error raised when an LLM request fails."""


def get_llm_base_url():
    return os.getenv("TIKBOT_LLM_BASE_URL", "").strip().rstrip("/")


def get_llm_model():
    return os.getenv("TIKBOT_LLM_MODEL", "").strip()


def get_llm_api_key():
    return os.getenv("TIKBOT_LLM_API_KEY", "").strip()


def get_llm_reasoning_effort():
    return os.getenv("TIKBOT_LLM_REASONING_EFFORT", "").strip()


def get_llm_system_prompt():
    prompt = os.getenv("TIKBOT_LLM_SYSTEM_PROMPT")
    if prompt is None:
        return DEFAULT_SYSTEM_PROMPT
    return prompt.strip()


def get_llm_max_history():
    raw = os.getenv("TIKBOT_LLM_MAX_HISTORY", str(DEFAULT_MAX_HISTORY))
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_MAX_HISTORY


def get_llm_timeout_seconds():
    raw = os.getenv("TIKBOT_LLM_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS))
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def get_llm_compression_timeout_seconds():
    raw = os.getenv(
        "TIKBOT_LLM_COMPRESSION_TIMEOUT",
        str(DEFAULT_COMPRESSION_TIMEOUT_SECONDS),
    )
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_COMPRESSION_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_COMPRESSION_TIMEOUT_SECONDS


def is_llm_compression_messages_enabled():
    if not is_dm_chat_configured():
        return False
    raw = os.getenv("TIKBOT_LLM_COMPRESSION_MESSAGES", "true").strip().lower()
    return raw not in _FALSE_ENV_VALUES


def get_allowed_dm_user_ids():
    raw = os.getenv("TIKBOT_DM_ALLOWED_USERS", "")
    tokens = re.split(r"[\s,]+", raw.strip())
    return {token for token in tokens if token}


def is_dm_chat_configured():
    return bool(get_llm_base_url() and get_llm_model())


def is_chat_allowed(user_id):
    if user_id is None or not is_dm_chat_configured():
        return False
    allowed = get_allowed_dm_user_ids()
    if not allowed or "*" in allowed:
        return True
    return str(user_id) in allowed


def is_dm_chat_allowed(user_id):
    return is_chat_allowed(user_id)


def contains_bot_mention(text, bot_user_id):
    if not text or bot_user_id is None:
        return False
    return bool(re.search(rf"<@!?{re.escape(str(bot_user_id))}>", text))


def strip_bot_mention(text, bot_user_id):
    cleaned = text or ""
    if bot_user_id is not None:
        cleaned = re.sub(rf"<@!?{re.escape(str(bot_user_id))}>", "", cleaned)
    return cleaned.strip()


def is_reset_command(text):
    return (text or "").strip().lower() in RESET_COMMANDS


def get_user_lock(user_id):
    loop = asyncio.get_running_loop()
    locks = _loop_user_locks.setdefault(loop, {})
    key = str(user_id)
    lock = locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        locks[key] = lock
    return lock


def build_chat_messages(history, user_message, system_prompt=None):
    prompt = get_llm_system_prompt() if system_prompt is None else system_prompt.strip()
    if prompt and "{current_date}" in prompt:
        prompt = prompt.replace("{current_date}", datetime.now().strftime("%B %d, %Y"))
    messages = []
    if prompt:
        messages.append({"role": "system", "content": prompt})
    for entry in history or []:
        role = entry.get("role")
        content = entry.get("content")
        if role in {"user", "assistant"} and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_message})
    return messages


def _strip_reasoning_blocks(text):
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    return cleaned if cleaned else text.strip()


def _extract_reply_text(payload):
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not choices or not isinstance(choices, list):
        raise LLMChatError("The local LLM returned an unexpected response.")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise LLMChatError("The local LLM returned an empty response.")
    return _strip_reasoning_blocks(content)


def _build_completions_url(base_url):
    normalized = base_url.strip().rstrip("/")
    if normalized.endswith("/chat/completions"):
        return normalized
    return f"{normalized}/chat/completions"


async def request_chat_completion(
    messages,
    *,
    base_url=None,
    model=None,
    api_key=None,
    timeout_seconds=None,
    reasoning_effort=None,
):
    resolved_base_url = get_llm_base_url() if base_url is None else base_url
    resolved_model = get_llm_model() if model is None else model
    resolved_api_key = get_llm_api_key() if api_key is None else api_key
    resolved_timeout = (
        get_llm_timeout_seconds() if timeout_seconds is None else timeout_seconds
    )
    resolved_reasoning_effort = (
        get_llm_reasoning_effort()
        if reasoning_effort is None
        else reasoning_effort.strip()
    )

    if not resolved_base_url or not resolved_model:
        raise LLMChatError("DM chat is not configured.")

    url = _build_completions_url(resolved_base_url)
    headers = {"Content-Type": "application/json"}
    if resolved_api_key:
        headers["Authorization"] = f"Bearer {resolved_api_key}"

    payload = {
        "model": resolved_model,
        "messages": messages,
        "stream": False,
    }
    if resolved_reasoning_effort:
        payload["reasoning_effort"] = resolved_reasoning_effort

    timeout = aiohttp.ClientTimeout(total=resolved_timeout)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, headers=headers) as response:
                if response.status >= 400:
                    body = (await response.text()).strip()
                    logger.warning(
                        "LLM endpoint returned HTTP %s: %s",
                        response.status,
                        body[:300],
                    )
                    raise LLMChatError(
                        f"The local LLM returned HTTP {response.status}."
                    )
                try:
                    data = await response.json()
                except Exception as exc:
                    logger.warning("Failed to parse LLM JSON response: %s", exc)
                    raise LLMChatError(
                        "The local LLM returned invalid JSON."
                    ) from exc
    except LLMChatError:
        raise
    except asyncio.TimeoutError as exc:
        logger.warning("LLM request timed out after %ss", resolved_timeout)
        raise LLMChatError(
            "The local LLM took too long to respond. Try again in a moment."
        ) from exc
    except aiohttp.ClientError as exc:
        logger.warning("Failed to reach LLM endpoint %s: %s", url, exc)
        raise LLMChatError(
            "Could not reach the local LLM host. Is the Mac mini online?"
        ) from exc

    return _extract_reply_text(data)


def split_discord_message(text, limit=DISCORD_MESSAGE_LIMIT):
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]

    chunks = []
    remaining = cleaned
    while len(remaining) > limit:
        window = remaining[:limit]
        split_at = window.rfind("\n\n")
        if split_at < limit // 3:
            split_at = window.rfind("\n")
        if split_at < limit // 3:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = limit

        chunk = remaining[:split_at].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


async def generate_dm_reply(
    conversation_key,
    prompt,
    *,
    load_history,
    save_message,
    clear_history,
    completion_fn=None,
    max_history=None,
    author_label=None,
):
    text = (prompt or "").strip()
    if not text:
        return (
            "Send me a text message to chat, `!reset` to clear our history, "
            "or start with 🎵 and a link for MP3 conversion."
        )

    history_limit = get_llm_max_history() if max_history is None else max_history
    complete = request_chat_completion if completion_fn is None else completion_fn

    async with get_user_lock(conversation_key):
        if is_reset_command(text):
            await clear_history(conversation_key)
            return "🧹 Cleared conversation history."

        stored_user_message = (
            f"{author_label}: {text}" if author_label else text
        )
        history = await load_history(conversation_key, history_limit)
        messages = build_chat_messages(history, stored_user_message)
        reply = await complete(messages)

        await save_message(conversation_key, "user", stored_user_message)
        await save_message(conversation_key, "assistant", reply)
        return reply


def _strip_surrounding_quotes(text):
    cleaned = (text or "").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        return cleaned[1:-1].strip()
    return cleaned


def build_compression_prompt(
    *,
    file_size_bytes=None,
    file_size_limit=None,
    duration_seconds=None,
    platform=None,
    author_name=None,
    user_stats=None,
    sample_messages=None,
):
    details = []
    if author_name:
        details.append(f"poster: {author_name}")
    if platform and platform != "unknown":
        details.append(f"platform: {platform}")
    if file_size_bytes and file_size_limit:
        details.append(
            f"file size: {file_size_bytes / 1_000_000:.1f}MB "
            f"(Discord limit: {file_size_limit / 1_000_000:.0f}MB)"
        )
    elif file_size_bytes:
        details.append(f"file size: {file_size_bytes / 1_000_000:.1f}MB")
    if duration_seconds and duration_seconds > 0:
        details.append(f"duration: {int(round(duration_seconds))}s")
    if isinstance(user_stats, dict):
        last_24h = int(user_stats.get("last_24h") or 0)
        last_7d = int(user_stats.get("last_7d") or 0)
        all_time = int(user_stats.get("all_time") or 0)
        if last_24h or last_7d or all_time:
            details.append(
                f"poster's video stats: {last_24h} in the last 24h, "
                f"{last_7d} in the last 7 days, {all_time} all-time"
            )

    examples_block = ""
    if sample_messages:
        picked = list(sample_messages)
        if len(picked) > 3:
            picked = random.sample(picked, 3)
        formatted = "\n".join(f"- {line}" for line in picked)
        examples_block = (
            "\nClassic TikBot compression lines for vibe inspiration "
            "(do NOT copy these, invent a fresh one):\n"
            f"{formatted}\n"
        )

    details_line = "; ".join(details) if details else "large video"
    return (
        "Write one short, funny Discord status message (1-2 short sentences max) "
        "telling the channel you are compressing a video that is too big for Discord. "
        f"Context: {details_line}."
        f"{examples_block}"
        "Output ONLY the message itself—no quotation marks, no @mentions, no explanation. "
        "Naturally roast the video size, platform, or the poster's recent posting habits if it's funny."
    )


async def generate_compression_message(
    *,
    file_size_bytes=None,
    file_size_limit=None,
    duration_seconds=None,
    platform=None,
    author_name=None,
    user_stats=None,
    sample_messages=None,
    completion_fn=None,
    timeout_seconds=None,
):
    prompt = build_compression_prompt(
        file_size_bytes=file_size_bytes,
        file_size_limit=file_size_limit,
        duration_seconds=duration_seconds,
        platform=platform,
        author_name=author_name,
        user_stats=user_stats,
        sample_messages=sample_messages,
    )
    messages = build_chat_messages([], prompt)
    complete = request_chat_completion if completion_fn is None else completion_fn
    resolved_timeout = (
        get_llm_compression_timeout_seconds()
        if timeout_seconds is None
        else timeout_seconds
    )
    if completion_fn is None:
        reply = await complete(messages, timeout_seconds=resolved_timeout)
    else:
        reply = await complete(messages)
    cleaned = _strip_surrounding_quotes(reply)
    if not cleaned:
        raise LLMChatError("Empty compression message generated.")
    return cleaned[:DISCORD_MESSAGE_LIMIT]
