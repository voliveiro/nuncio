"""
Nuncio Telegram Interface

Bidirectional Telegram bot for Nuncio. Only Vernie's Telegram user ID
(stored in keys/telegram_user_id.key) is allowed to send messages.

Run with:  python3 agents/telegram_interface.py

Shares conversation_history.json and memory.json with the terminal interface.
Messages are tagged [Via Telegram] in history so Nuncio knows the source.
"""

import asyncio
import base64
import datetime
import json
import mimetypes
import os
import sys
import threading
import time

# Load API key from file if not already in environment (needed for systemd/non-interactive envs)
if not os.environ.get('ANTHROPIC_API_KEY'):
    key_file = os.path.join(os.path.dirname(__file__), '..', 'keys', 'anthropic.key')
    if os.path.exists(key_file):
        with open(key_file) as f:
            os.environ['ANTHROPIC_API_KEY'] = f.read().strip()

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

# Import nuncio core (functions, tools, client, constants)
sys.path.insert(0, os.path.dirname(__file__))
import nuncio as n

# --- Config ---
BOT_TOKEN_FILE = os.path.join(os.path.dirname(__file__), '..', 'keys', 'telegram.key')
USER_ID_FILE = os.path.join(os.path.dirname(__file__), '..', 'keys', 'telegram_user_id.key')

with open(BOT_TOKEN_FILE) as f:
    BOT_TOKEN = f.read().strip()
with open(USER_ID_FILE) as f:
    ALLOWED_USER_ID = int(f.read().strip())

# --- Global state (set in main()) ---
_turn_lock: asyncio.Lock = None          # Serialise one Nuncio turn at a time
_bot_loop: asyncio.AbstractEventLoop = None
_bot_application: Application = None

# --- Message aggregation (join rapid successive messages from split pastes) ---
_BUFFER_DELAY = 1.5  # seconds to wait for more messages before processing
_pending_messages: list[str] = []
_buffer_task: asyncio.Task | None = None

# --- Confirmation bridge (sync executor thread ↔ async event loop) ---

_pending_lock = threading.Lock()
_pending_confirmation = None  # PendingConfirmation | None


class PendingConfirmation:
    def __init__(self):
        self.event = threading.Event()
        self.confirmed: bool = False


def request_confirmation_sync(tool_name: str, tool_input: dict, chat_id: int) -> bool:
    """
    Called from the sync Nuncio executor thread.
    Sends an inline-keyboard message to Telegram and blocks until Vernie
    taps Confirm or Cancel (or a 2-minute timeout, which denies).
    Returns True if confirmed, False otherwise.
    """
    global _pending_confirmation

    text = f"Nuncio wants to use: {tool_name}\n\n{json.dumps(tool_input, indent=2)}"
    if tool_name == "remember" and tool_input.get("source") == "external_url":
        text += "\n\nMemory derived from external content — verify before confirming."

    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✓ Confirm", callback_data="confirm"),
        InlineKeyboardButton("✗ Cancel",  callback_data="cancel"),
    ]])

    pending = PendingConfirmation()
    with _pending_lock:
        _pending_confirmation = pending

    # Send the keyboard message from within the async loop
    send_future = asyncio.run_coroutine_threadsafe(
        _bot_application.bot.send_message(
            chat_id, text, reply_markup=keyboard
        ),
        _bot_loop,
    )
    try:
        send_future.result(timeout=10)
    except Exception as e:
        print(f"[Telegram] Failed to send confirmation message: {e}")
        with _pending_lock:
            _pending_confirmation = None
        return False

    # Block until Vernie taps a button (or timeout)
    responded = pending.event.wait(timeout=120)
    if not responded:
        with _pending_lock:
            _pending_confirmation = None
        asyncio.run_coroutine_threadsafe(
            _bot_application.bot.send_message(chat_id, "⏱ Confirmation timed out. Action cancelled."),
            _bot_loop,
        )
        return False

    return pending.confirmed


async def handle_callback(update: Update, context) -> None:
    """Handle Confirm / Cancel button presses."""
    global _pending_confirmation

    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        return  # Query too old (stale button from a previous session)

    if query.from_user.id != ALLOWED_USER_ID:
        return

    with _pending_lock:
        pending = _pending_confirmation
        _pending_confirmation = None

    if pending is None:
        try:
            await query.edit_message_text(query.message.text + "\n\n(No pending confirmation.)")
        except Exception:
            pass
        return

    pending.confirmed = (query.data == "confirm")
    pending.event.set()

    status = "✓ Confirmed" if pending.confirmed else "✗ Cancelled"
    try:
        await query.edit_message_text(query.message.text + f"\n\n{status}")
    except Exception:
        pass  # edit_message_text can fail if content is unchanged


# --- Nuncio conversation turn (sync, runs in executor thread) ---

def run_nuncio_turn(user_input: str, chat_id: int) -> str:
    """
    Runs one full Nuncio turn synchronously (designed for run_in_executor).
    Loads and saves shared conversation history on every call so state
    is consistent with terminal sessions.
    Returns Nuncio's text reply (empty string if response had no text).
    """
    conversation_history = n.load_history()
    memory_section = n.load_memory_for_prompt()
    book_scout_status = n.book_scout_prompt_fragment()

    _soul_path = os.path.join(os.path.dirname(__file__), 'soul.md')
    with open(_soul_path) as _f:
        _soul_template = _f.read()
    system_prompt = _soul_template.format(
        today=datetime.datetime.now().strftime("%A, %d %B %Y"),
        nuncio_folder=n.NUNCIO_FOLDER,
        book_scout_status=book_scout_status,
        memory_section=memory_section,
    )
    system_prompt += "\nThis conversation is via Telegram. You can send Vernie proactive Telegram messages using the send_telegram_message tool."

    if isinstance(user_input, list):
        user_content = user_input  # multimodal — caller includes [Via Telegram] in text block
    else:
        user_content = [{"type": "text", "text": f"[Via Telegram] {user_input}"}]
    conversation_history.append({
        "role": "user",
        "content": user_content,
    })

    tool_call_counts: dict[str, int] = {}
    MAX_TOOL_RETRIES = 8
    SILENT_TOOLS = {"run_book_scout"}

    while True:
        # Call Claude with retries on overload
        for attempt in range(3):
            try:
                response = n.client.messages.create(
                    model="claude-sonnet-4-6",
                    max_tokens=4096,
                    system=system_prompt,
                    tools=n.tools,
                    messages=conversation_history,
                )
                break
            except Exception as e:
                if attempt < 2:
                    time.sleep(15)
                else:
                    n.notify_failure("Anthropic API (Telegram)", str(e))
                    raise

        if response.stop_reason == "tool_use":
            tool_results = []

            for block in response.content:
                if block.type != "tool_use":
                    continue

                tool_name = block.name
                tool_input = block.input
                result = None
                confirmation_status = "not_required"

                if tool_name in n.CONFIRMATION_REQUIRED:
                    confirmed = request_confirmation_sync(tool_name, tool_input, chat_id)
                    if not confirmed:
                        result = "Action cancelled by user."
                        confirmation_status = "denied"
                        n.append_action_log(tool_name, tool_input, result, confirmation_status)
                    else:
                        confirmation_status = "granted"

                if result is None:
                    tool_call_counts[tool_name] = tool_call_counts.get(tool_name, 0) + 1
                    if tool_call_counts[tool_name] > MAX_TOOL_RETRIES:
                        result = json.dumps({
                            "status": "error",
                            "reason": "retry_limit_reached",
                            "retryable": False,
                            "detail": f"{tool_name} called too many times. Report this failure to Vernie and do not retry.",
                        })
                        n.append_action_log(tool_name, tool_input, result, confirmation_status)
                    else:
                        if tool_name not in SILENT_TOOLS:
                            print(f"[Telegram][Tool: {tool_name}]")
                        result = n.execute_tool(tool_name, tool_input)
                        n.append_action_log(tool_name, tool_input, result, confirmation_status)
                        if n._is_error_result(result):
                            n.notify_failure(f"tool: {tool_name}", result)

                MAX_LEN = 10000
                history_result = (
                    result[:MAX_LEN] + "\n[...truncated...]"
                    if isinstance(result, str) and len(result) > MAX_LEN
                    else result
                )
                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": history_result,
                })

            # Serialise assistant turn into history
            serialized = []
            for block in response.content:
                if block.type == "text" and block.text:
                    serialized.append({"type": "text", "text": block.text})
                elif block.type == "tool_use":
                    serialized.append({
                        "type": "tool_use",
                        "id": block.id,
                        "name": block.name,
                        "input": block.input,
                    })
            conversation_history.append({"role": "assistant", "content": serialized})
            conversation_history.append({"role": "user", "content": tool_results})

        elif response.stop_reason == "pause_turn":
            # Server tool (web_search) paused mid-turn — send content back to let it continue
            conversation_history.append({
                "role": "assistant",
                "content": [b.model_dump(exclude_none=True) for b in response.content],
            })

        else:
            # end_turn — extract reply, save, return. Server tools like web_search put
            # their results between text blocks, so join every text block, not just the first.
            reply = "\n\n".join(b.text for b in response.content if b.type == "text" and b.text.strip())
            if reply:
                conversation_history.append({
                    "role": "assistant",
                    "content": [{"type": "text", "text": reply}],
                })
            n.save_history(conversation_history)
            return reply


# --- Telegram message handler ---

async def _download_attachment(update: Update, context) -> str | None:
    """
    Downloads the file attached to a message (document or highest-res photo)
    into NUNCIO_FOLDER. Returns the saved file path, or None on failure.
    """
    msg = update.message
    tg_file = None
    filename = None

    if msg.document:
        tg_file = await context.bot.get_file(msg.document.file_id)
        filename = msg.document.file_name or f"attachment_{msg.document.file_id}"
    elif msg.photo:
        # Telegram sends multiple resolutions; take the largest
        photo = max(msg.photo, key=lambda p: p.file_size or 0)
        tg_file = await context.bot.get_file(photo.file_id)
        filename = f"photo_{photo.file_id}.jpg"

    if tg_file is None:
        return None

    dest = os.path.join(n.NUNCIO_FOLDER, filename)
    await tg_file.download_to_drive(dest)
    return dest


async def _flush_messages(chat_id: int, context) -> None:
    """
    Called after _BUFFER_DELAY seconds of silence. Joins all buffered message
    parts into one string and sends a single turn to Nuncio.
    Handles the case where a pasted block is split into multiple Telegram messages.
    """
    global _pending_messages, _buffer_task

    await asyncio.sleep(_BUFFER_DELAY)

    # Drain the buffer
    parts = _pending_messages[:]
    _pending_messages.clear()
    _buffer_task = None

    user_text = "\n\n".join(parts)

    async with _turn_lock:
        await context.bot.send_chat_action(chat_id, "typing")
        loop = asyncio.get_running_loop()
        try:
            reply = await loop.run_in_executor(None, run_nuncio_turn, user_text, chat_id)
        except Exception as e:
            await context.bot.send_message(chat_id, f"⚠️ Nuncio encountered an error: {e}")
            return

    if not reply:
        reply = "[Nuncio completed the action with no text response]"

    for i in range(0, len(reply), 4096):
        await context.bot.send_message(chat_id, reply[i:i + 4096])


async def handle_message(update: Update, context) -> None:
    """Handle incoming text messages from Vernie."""
    global _pending_messages, _buffer_task

    if update.effective_user.id != ALLOWED_USER_ID:
        return  # Silently ignore anyone else

    chat_id = update.effective_chat.id
    _pending_messages.append(update.message.text)

    # Cancel any existing flush timer and restart it so we keep waiting for more parts
    if _buffer_task is not None:
        _buffer_task.cancel()
    _buffer_task = asyncio.get_running_loop().create_task(
        _flush_messages(chat_id, context)
    )


async def handle_file(update: Update, context) -> None:
    """Handle incoming document or photo messages from Vernie."""
    if update.effective_user.id != ALLOWED_USER_ID:
        return

    chat_id = update.effective_chat.id

    file_path = await _download_attachment(update, context)
    if file_path is None:
        await context.bot.send_message(chat_id, "⚠️ Could not download the attached file.")
        return

    caption = update.message.caption or ""

    # Determine if Claude can view this as an image
    VIEWABLE = {"image/jpeg", "image/png", "image/gif", "image/webp"}
    is_photo = bool(update.message.photo)
    media_type = "image/jpeg" if is_photo else (mimetypes.guess_type(file_path)[0] or "")
    is_image = media_type in VIEWABLE

    if is_image:
        with open(file_path, "rb") as img_f:
            image_data = base64.standard_b64encode(img_f.read()).decode("utf-8")
        text = caption if caption else "I've sent you this image — what would you like me to do with it?"
        user_content = [
            {"type": "text", "text": f"[Via Telegram] {text}\n[Image saved to: {file_path}]"},
            {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": image_data}},
        ]
    else:
        text = f"{caption}\n\n[Attached file saved to: {file_path}]" if caption else f"[Attached file saved to: {file_path}] — what would you like me to do with it?"
        user_content = f"[Via Telegram] {text}"

    async with _turn_lock:
        await context.bot.send_chat_action(chat_id, "typing")
        loop = asyncio.get_running_loop()
        try:
            reply = await loop.run_in_executor(None, run_nuncio_turn, user_content, chat_id)
        except Exception as e:
            await context.bot.send_message(chat_id, f"⚠️ Nuncio encountered an error: {e}")
            return

    if not reply:
        reply = "[Nuncio completed the action with no text response]"

    for i in range(0, len(reply), 4096):
        await context.bot.send_message(chat_id, reply[i:i + 4096])


# --- Entry point ---

async def _post_init(application: Application) -> None:
    global _turn_lock, _bot_loop, _bot_application
    _turn_lock = asyncio.Lock()
    _bot_loop = asyncio.get_running_loop()
    _bot_application = application
    print(f"Nuncio Telegram interface starting. Listening for user ID {ALLOWED_USER_ID}...")


if __name__ == "__main__":
    application = Application.builder().token(BOT_TOKEN).concurrent_updates(True).post_init(_post_init).build()
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    application.add_handler(MessageHandler(filters.Document.ALL | filters.PHOTO, handle_file))
    application.add_handler(CallbackQueryHandler(handle_callback))
    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    except KeyboardInterrupt:
        print("\nNuncio Telegram interface stopped.")
