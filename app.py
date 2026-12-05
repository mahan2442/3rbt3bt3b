# -*- coding: utf-8 -*-
"""ROYAL Bale bot for Render Web Service.

Environment variables:
  TOKEN     - Bale bot token (keep secret; never put it in source code)
  OWNER_ID  - Numeric Bale user ID to promote
"""

import os
import time
import json
import logging
import threading
import requests
from flask import Flask, jsonify

TOKEN = os.getenv("TOKEN", "").strip()
try:
    OWNER_ID = int(os.getenv("OWNER_ID", "").strip())
except (TypeError, ValueError):
    OWNER_ID = 0

API_BASE = f"https://tapi.bale.ai/bot{TOKEN}/"
POLL_TIMEOUT = 25
RETRY_DELAY = 5
REQUEST_TIMEOUT = 40
VERIFY_ATTEMPTS = 4
VERIFY_INTERVAL = 2

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("royal-bale")
app = Flask(__name__)

poller_started = False
poller_lock = threading.Lock()
BOT_ID = 0

# Bale's documented promoteChatMember permissions.
# For groups/supergroups, channel-only permissions are omitted.
GROUP_PERMISSIONS = {
    "can_be_edited": True,
    "can_change_info": True,
    "can_delete_messages": True,
    "can_invite_users": True,
    "can_restrict_members": True,
    "can_pin_messages": True,
    "can_promote_members": True,
    "can_send_messages": True,
    "can_send_media_messages": True,
    "can_see_members": True,
}

CHANNEL_PERMISSIONS = {
    **GROUP_PERMISSIONS,
    "can_post_messages": True,
    "can_edit_messages": True,
    "can_reply_to_story": True,
    "can_send_link_message": True,
    "can_send_forwarded_message": True,
    "can_add_story": True,
}


def api_call(method, payload=None):
    """Call Bale API and preserve the complete response for diagnostics."""
    if not TOKEN:
        raise RuntimeError("TOKEN environment variable is missing.")

    response = requests.post(
        API_BASE + method,
        json=payload or {},
        timeout=REQUEST_TIMEOUT
    )

    try:
        data = response.json()
    except ValueError:
        raise RuntimeError(
            f"{method}: Bale returned non-JSON HTTP {response.status_code}: "
            f"{response.text[:1000]}"
        )

    log.info(
        "BALE API %s: http_status=%s response=%s",
        method, response.status_code,
        json.dumps(data, ensure_ascii=False, default=str)[:3000]
    )

    response.raise_for_status()
    if not isinstance(data, dict) or not data.get("ok", False):
        description = data.get("description", "Unknown Bale API error") if isinstance(data, dict) else str(data)
        raise RuntimeError(f"{method} failed: {description}")

    return data.get("result")


def initialize_bot_identity():
    global BOT_ID
    me = api_call("getMe") or {}
    BOT_ID = me.get("id", 0)
    log.info(
        "Connected to Bale bot: id=%s username=%s",
        BOT_ID, me.get("username", "")
    )


def get_member(chat_id, user_id):
    result = api_call("getChatMember", {
        "chat_id": chat_id,
        "user_id": user_id
    })
    return result or {}


def lift_owner_restrictions(chat_id, owner_member):
    """If owner is restricted, request removal of ordinary messaging limits.

    This does not grant administrator rights; promotion is a separate API call.
    """
    if owner_member.get("status") != "restricted":
        return

    log.warning(
        "OWNER IS RESTRICTED; requesting removal of member restrictions first. "
        "chat_id=%s owner_id=%s member=%s",
        chat_id, OWNER_ID, owner_member
    )

    result = api_call("restrictChatMember", {
        "chat_id": chat_id,
        "user_id": OWNER_ID,
        "can_send_messages": True,
        "can_send_media_messages": True,
        "can_send_other_messages": True,
        "can_add_web_page_previews": True,
        "until_date": 0
    })
    log.info(
        "UNRESTRICT RESPONSE: chat_id=%s owner_id=%s result=%s",
        chat_id, OWNER_ID, result
    )


def verify_owner_admin(chat_id, title, chat_type):
    last_member = {}
    for attempt in range(1, VERIFY_ATTEMPTS + 1):
        time.sleep(VERIFY_INTERVAL)
        last_member = get_member(chat_id, OWNER_ID)
        status = last_member.get("status", "unknown")
        log.info(
            "OWNER VERIFY attempt=%s/%s chat_id=%s status=%s member=%s",
            attempt, VERIFY_ATTEMPTS, chat_id, status, last_member
        )
        if status == "administrator":
            permissions = {
                key: value for key, value in last_member.items()
                if key.startswith("can_")
            }
            log.info(
                "OWNER VERIFIED AS ADMIN: owner=%s chat_id=%s title=%s "
                "type=%s permissions=%s",
                OWNER_ID, chat_id, title, chat_type, permissions
            )
            try:
                api_call("sendMessage", {
                    "chat_id": chat_id,
                    "text": "✅ وضعیت حساب مالک بررسی شد: اکنون مدیر گروه/کانال است."
                })
            except Exception:
                log.exception("Could not send success message.")
            return True, last_member

    log.error(
        "OWNER PROMOTION NOT VERIFIED after %s checks: owner=%s chat_id=%s "
        "title=%s type=%s final_member=%s",
        VERIFY_ATTEMPTS, OWNER_ID, chat_id, title, chat_type, last_member
    )
    try:
        api_call("sendMessage", {
            "chat_id": chat_id,
            "text": (
                "⚠️ درخواست ارتقا ارسال شد، اما وضعیت مدیر بودن مالک تأیید نشد. "
                "جزئیات پاسخ API در لاگ Render ثبت شده است."
            )
        })
    except Exception:
        log.exception("Could not send verification warning.")
    return False, last_member


def promote_owner(chat_id, chat_type, title="unknown"):
    if OWNER_ID <= 0:
        raise RuntimeError("OWNER_ID is missing or invalid.")
    if not BOT_ID:
        initialize_bot_identity()

    # Verify the bot's actual status and promotion permission.
    bot_member = get_member(chat_id, BOT_ID)
    log.info(
        "ROYAL PERMISSIONS IN TARGET CHAT: chat_id=%s member=%s",
        chat_id, bot_member
    )
    if bot_member.get("status") != "administrator":
        raise RuntimeError(
            "ROYAL is not an administrator in this chat. "
            f"getChatMember returned: {bot_member}"
        )
    if not bot_member.get("can_promote_members", False):
        raise RuntimeError(
            "ROYAL does not have can_promote_members=True. "
            f"getChatMember returned: {bot_member}"
        )

    # A restricted member must first have their restrictions lifted.
    owner_before = get_member(chat_id, OWNER_ID)
    log.info(
        "OWNER STATUS BEFORE PROMOTION: chat_id=%s owner_id=%s member=%s",
        chat_id, OWNER_ID, owner_before
    )
    if owner_before.get("status") == "administrator":
        log.info("Owner is already an administrator in chat %s.", chat_id)
        return True

    if owner_before.get("status") == "restricted":
        lift_owner_restrictions(chat_id, owner_before)
        time.sleep(2)
        owner_after_unrestrict = get_member(chat_id, OWNER_ID)
        log.info(
            "OWNER STATUS AFTER UNRESTRICT REQUEST: chat_id=%s member=%s",
            chat_id, owner_after_unrestrict
        )
        if owner_after_unrestrict.get("status") == "restricted":
            log.error(
                "Bale still reports owner as restricted after restrictChatMember. "
                "Will not claim success; continuing to capture promote response."
            )

    permissions = (
        CHANNEL_PERMISSIONS if chat_type == "channel"
        else GROUP_PERMISSIONS
    )
    promote_payload = {
        "chat_id": chat_id,
        "user_id": OWNER_ID,
        **permissions
    }

    log.info(
        "PROMOTE REQUEST: chat_id=%s owner_id=%s payload=%s",
        chat_id, OWNER_ID, promote_payload
    )
    promote_result = api_call("promoteChatMember", promote_payload)
    log.info(
        "PROMOTE RAW RESULT: chat_id=%s owner_id=%s result=%s",
        chat_id, OWNER_ID, promote_result
    )

    verified, _ = verify_owner_admin(chat_id, title, chat_type)
    return verified


def handle_membership_update(update):
    change = update.get("my_chat_member")
    if not isinstance(change, dict):
        return

    chat = change.get("chat") or {}
    member = change.get("new_chat_member") or {}
    chat_type = chat.get("type")
    status = member.get("status")
    chat_id = chat.get("id")
    title = chat.get("title") or chat_id

    if chat_type not in ("group", "supergroup", "channel"):
        return

    log.info(
        "ROYAL membership update: chat_id=%s type=%s title=%s status=%s member=%s",
        chat_id, chat_type, title, status, member
    )
    if status in ("left", "kicked"):
        log.warning("ROYAL was removed from %s '%s'.", chat_type, title)
        return
    if status != "administrator":
        return
    if not member.get("can_promote_members", False):
        log.warning(
            "ROYAL is admin in %s '%s' but update does not show "
            "can_promote_members=True.", chat_type, title
        )
        return

    try:
        promote_owner(chat_id, chat_type, title)
    except Exception:
        log.exception(
            "Automatic owner promotion failed in %s '%s'.",
            chat_type, title
        )


def handle_owner_command(update):
    """Owner-only command:
       In a group: /promote_me
       In private: /promote_me <chat_id>
    """
    message = update.get("message")
    if not isinstance(message, dict):
        return

    sender = message.get("from") or {}
    if str(sender.get("id")) != str(OWNER_ID):
        return

    text_value = (message.get("text") or "").strip()
    if not text_value:
        return
    parts = text_value.split()
    command = parts[0].split("@", 1)[0].lower()
    if command != "/promote_me":
        return

    current_chat = message.get("chat") or {}
    current_type = current_chat.get("type")
    current_id = current_chat.get("id")

    try:
        if current_type in ("group", "supergroup"):
            if len(parts) != 1:
                raise ValueError("In a group, use only /promote_me.")
            target_id = current_id
            target_type = current_type
            title = current_chat.get("title") or target_id
        elif current_type == "private":
            if len(parts) != 2:
                raise ValueError(
                    "In private chat, use /promote_me <chat_id>."
                )
            target_id = int(parts[1])
            target = api_call("getChat", {"chat_id": target_id})
            target_type = target.get("type")
            title = target.get("title") or target_id
            if target_type not in ("group", "supergroup", "channel"):
                raise ValueError(
                    "Target must be a group, supergroup, or channel."
                )
        else:
            raise ValueError(
                "Run this command in a group, or privately with a chat ID."
            )

        promote_owner(target_id, target_type, title)
        log.info(
            "Manual /promote_me command completed: chat_id=%s title=%s",
            target_id, title
        )
    except Exception as exc:
        log.exception("Manual /promote_me failed: %s", exc)
        try:
            api_call("sendMessage", {
                "chat_id": current_id,
                "text": f"❌ عملیات انجام نشد: {str(exc)[:500]}"
            })
        except Exception:
            log.exception("Could not send command error message.")


def polling_loop():
    offset = None
    log.info("ROYAL polling loop started.")
    try:
        initialize_bot_identity()
    except Exception:
        log.exception("Initial getMe failed; polling will retry.")
    while True:
        try:
            payload = {
                "timeout": POLL_TIMEOUT,
                "allowed_updates": ["my_chat_member", "message"]
            }
            if offset is not None:
                payload["offset"] = offset
            updates = api_call("getUpdates", payload) or []
            for update in updates:
                log.info(
                    "Bale update received: update_id=%s keys=%s",
                    update.get("update_id"), list(update.keys())
                )
                update_id = update.get("update_id")
                if isinstance(update_id, int):
                    offset = update_id + 1
                if "my_chat_member" in update:
                    handle_membership_update(update)
                if "message" in update:
                    handle_owner_command(update)
        except requests.RequestException:
            log.exception("Network error while polling Bale.")
            time.sleep(RETRY_DELAY)
        except Exception:
            log.exception("Unexpected polling error.")
            time.sleep(RETRY_DELAY)


def start_poller_once():
    global poller_started
    with poller_lock:
        if poller_started:
            return
        poller_started = True
        threading.Thread(
            target=polling_loop,
            name="royal-bale-poller",
            daemon=True
        ).start()


@app.get("/")
def index():
    return jsonify({
        "name": "ROYAL",
        "status": "running",
        "health": "/health",
        "owner_command": "/promote_me"
    })


@app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "bot_configured": bool(TOKEN and OWNER_ID > 0)
    }), 200


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Missing TOKEN environment variable.")
    if OWNER_ID <= 0:
        raise SystemExit("OWNER_ID must be a positive numeric Bale user ID.")
    start_poller_once()
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
else:
    if TOKEN and OWNER_ID > 0:
        start_poller_once()
