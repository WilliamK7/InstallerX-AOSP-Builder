"""Send one AOSP APK or status message to one configured Telegram private chat."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Any
from urllib import error, parse, request

from common import validate_apk_filename


MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_CAPTION_LENGTH = 1024
MAX_TEXT_LENGTH = 4096
MAX_RETRY_AFTER_SECONDS = 30
BOT_TOKEN_RE = re.compile(r"^[0-9]+:[A-Za-z0-9_-]+$")
PRIVATE_CHAT_ID_RE = re.compile(r"^[1-9][0-9]*$")


def load_credentials(
    token: str | None = None,
    raw_chat_id: str | None = None,
) -> tuple[str, int]:
    """Load and validate BOT_TOKEN and positive numeric private CHAT_ID."""
    resolved_token = (token if token is not None else os.environ.get("BOT_TOKEN", "")).strip()
    resolved_chat = (raw_chat_id if raw_chat_id is not None else os.environ.get("CHAT_ID", "")).strip()
    if not BOT_TOKEN_RE.fullmatch(resolved_token):
        raise RuntimeError("BOT_TOKEN is missing or malformed.")
    if not PRIVATE_CHAT_ID_RE.fullmatch(resolved_chat):
        raise RuntimeError(
            "CHAT_ID must be your positive numeric private-chat ID, not a username or group ID."
        )
    return resolved_token, int(resolved_chat)


def _extract_retry_after(exc: error.HTTPError) -> int | None:
    if exc.code != 429:
        return None
    try:
        payload = json.loads(exc.read().decode("utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    params = payload.get("parameters")
    if not isinstance(params, dict):
        return None
    retry_after = params.get("retry_after")
    if isinstance(retry_after, int) and 0 < retry_after <= MAX_RETRY_AFTER_SECONDS:
        return retry_after
    return None


def call_api(
    token: str,
    method: str,
    fields: dict[str, Any],
    *,
    apk: Path | None = None,
    filename: str | None = None,
    timeout: int = 300,
    max_429_retries: int = 2,
) -> Any:
    """Invoke a Telegram Bot API method with safe multipart encoding and 429 backoff."""
    if apk is None:
        body = parse.urlencode(fields).encode("utf-8")
        content_type = "application/x-www-form-urlencoded"
    else:
        safe_filename = validate_apk_filename(filename or apk.name)
        boundary = secrets.token_hex(24)
        parts = []
        for name, value in fields.items():
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )
        parts.extend(
            [
                (
                    f"--{boundary}\r\n"
                    'Content-Disposition: form-data; name="document"; '
                    f'filename="{safe_filename}"\r\n'
                    "Content-Type: application/vnd.android.package-archive\r\n\r\n"
                ).encode("utf-8"),
                apk.read_bytes(),
                f"\r\n--{boundary}--\r\n".encode("utf-8"),
            ]
        )
        body = b"".join(parts)
        content_type = f"multipart/form-data; boundary={boundary}"

    api_url = f"https://api.telegram.org/bot{token}/{method}"
    for attempt in range(max_429_retries + 1):
        api_request = request.Request(
            api_url,
            data=body,
            headers={"Content-Type": content_type},
            method="POST",
        )
        try:
            with request.urlopen(api_request, timeout=timeout) as response:
                payload = json.load(response)
            break
        except error.HTTPError as exc:
            # HTTP 429 means Telegram explicitly rejected the request before delivering it.
            retry_after = _extract_retry_after(exc)
            if retry_after is not None and attempt < max_429_retries:
                time.sleep(retry_after)
                continue
            # Never expose request URL or traceback containing the bot token.
            raise RuntimeError(
                f"Telegram {method} failed (HTTP {exc.code}). "
                "Check BOT_TOKEN, CHAT_ID, /start and whether the bot is blocked."
            ) from None
        except (error.URLError, TimeoutError, OSError):
            # Never blindly retry network timeouts on sendDocument to avoid duplicate sends.
            raise RuntimeError(f"Telegram {method} failed: network connection error or timeout.") from None
        except ValueError:
            raise RuntimeError(f"Telegram {method} returned invalid JSON.") from None

    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise RuntimeError(f"Telegram rejected {method}; check the bot configuration.")
    return payload.get("result")


def private_chat(token: str, chat_id: int) -> int:
    """Confirm CHAT_ID resolves to a private chat matching the configured numeric ID."""
    chat = call_api(token, "getChat", {"chat_id": chat_id}, timeout=30)
    if (
        not isinstance(chat, dict)
        or chat.get("type") != "private"
        or chat.get("id") != chat_id
    ):
        raise RuntimeError(
            "CHAT_ID must identify your private chat; groups and channels are not allowed."
        )
    return chat_id


def send_text(token: str, chat_id: int, text: str) -> dict[str, Any]:
    """Validate private chat and send one plain text message."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Telegram message text must not be empty.")
    if len(cleaned) > MAX_TEXT_LENGTH:
        raise ValueError(f"Telegram message exceeds {MAX_TEXT_LENGTH} characters.")
    verified_id = private_chat(token, chat_id)
    result = call_api(
        token,
        "sendMessage",
        {"chat_id": verified_id, "text": cleaned, "disable_web_page_preview": "true"},
        timeout=60,
    )
    return result if isinstance(result, dict) else {}


def send_document(
    token: str,
    chat_id: int,
    apk: Path,
    *,
    filename: str | None = None,
    caption: str = "",
) -> dict[str, Any]:
    """Validate private chat, APK bounds, and send the APK document."""
    if not apk.is_file() or apk.suffix.lower() != ".apk":
        raise RuntimeError("The APK file does not exist or has the wrong extension.")
    size = apk.stat().st_size
    if not 0 < size <= MAX_DOCUMENT_BYTES:
        raise RuntimeError("The APK must be nonempty and no larger than the Bot API's 50 MB limit.")
    if len(caption) > MAX_CAPTION_LENGTH:
        raise ValueError(f"Telegram caption exceeds {MAX_CAPTION_LENGTH} characters.")
    safe_filename = validate_apk_filename(filename or apk.name)
    verified_id = private_chat(token, chat_id)
    fields: dict[str, Any] = {"chat_id": verified_id}
    if caption:
        fields["caption"] = caption
    result = call_api(token, "sendDocument", fields, apk=apk, filename=safe_filename, timeout=300)
    return result if isinstance(result, dict) else {}


def redact_token(message: str, token: str | None = None) -> str:
    """Defensively strip the bot token from any error message."""
    secret = (token if token is not None else os.environ.get("BOT_TOKEN", "")).strip()
    if secret:
        return message.replace(secret, "[redacted]")
    return message


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", nargs="?", help="Path to the AOSP PackageInstaller APK")
    parser.add_argument("--filename", help="Safe filename reported to Telegram (defaults to APK basename)")
    parser.add_argument("--caption", default="", help="Optional APK caption (<= 1024 chars)")
    parser.add_argument("--text", help="Send a plain status message")
    parser.add_argument("--check", action="store_true", help="Validate the private chat without sending")
    args = parser.parse_args(argv)

    if sum((args.apk is not None, args.text is not None, args.check)) != 1:
        parser.error("choose exactly one APK path, --text, or --check")
    if (args.caption or args.filename) and not args.apk:
        parser.error("--caption and --filename require an APK path")

    token, chat_id = load_credentials()
    if args.check:
        private_chat(token, chat_id)
        print("Telegram private-chat configuration is valid.")
    elif args.text is not None:
        result = send_text(token, chat_id, args.text)
        print(f"Status message sent (message_id={result.get('message_id')}).")
    else:
        result = send_document(
            token,
            chat_id,
            Path(args.apk),
            filename=args.filename,
            caption=args.caption,
        )
        print(f"AOSP APK sent (message_id={result.get('message_id')}).")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"ERROR: {redact_token(str(exc))}", file=sys.stderr)
        sys.exit(1)
