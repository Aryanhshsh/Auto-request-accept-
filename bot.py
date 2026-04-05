import asyncio
import sqlite3
import time
import json
import zipfile
import io
import os
import re
from datetime import datetime, timedelta
from pyrogram import Client, filters, raw
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.errors import SessionPasswordNeeded, FloodWait, PeerIdInvalid, ChannelPrivate, UsernameNotOccupied

# ================= CONFIGURATION =================
BOT_TOKEN = "8668404946:AAHF78DOykH_NzaPiSL1aOlUoEbTnz_b6ag"
API_ID = 39126097  # Replace with your API ID
API_HASH = "7681c308c7c57161e0a4bbcb2df04192"  # Replace with your API Hash
SUPER_OWNER_ID = 8357616459  # Replace with your Telegram User ID

# ================= DATABASE SETUP =================
conn = sqlite3.connect("bot_database.db", check_same_thread=False)
cursor = conn.cursor()
cursor.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)")
cursor.execute("CREATE TABLE IF NOT EXISTS subscriptions (user_id INTEGER PRIMARY KEY, expiry_date TEXT)")
cursor.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
cursor.execute("CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY)") # For broadcasting
cursor.execute("CREATE TABLE IF NOT EXISTS user_sessions (user_id INTEGER PRIMARY KEY, session_string TEXT)") # For saving login
conn.commit()

# ================= STATE MANAGEMENT =================
user_states = {}
user_data = {}     # Stores temporary data like channel_id, delay
login_data = {}    
user_clients = {}  
bulk_stop_flags = {}  # For stopping bulk processes

app = Client("my_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN)

# ================= HELPER FUNCTIONS =================
def is_admin(user_id):
    if user_id == SUPER_OWNER_ID:
        return True
    cursor.execute("SELECT user_id FROM admins WHERE user_id=?", (user_id,))
    return bool(cursor.fetchone())

def is_subscribed(user_id):
    if user_id == SUPER_OWNER_ID:
        return True
    cursor.execute("SELECT expiry_date FROM subscriptions WHERE user_id=?", (user_id,))
    row = cursor.fetchone()
    if row:
        expiry = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
        if datetime.now() < expiry:
            return True
        else:
            cursor.execute("DELETE FROM subscriptions WHERE user_id=?", (user_id,))
            conn.commit()
    return False

def add_user(user_id):
    cursor.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
    conn.commit()

DEFAULT_WELCOME = "Hello {name}, your request to join the channel has been accepted! Welcome!"

def get_welcome_message():
    cursor.execute("SELECT value FROM settings WHERE key='welcome_msg'")
    row = cursor.fetchone()
    return row[0] if row else DEFAULT_WELCOME

def set_welcome_message(msg):
    cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('welcome_msg', ?)", (msg,))
    conn.commit()

def reset_welcome_message():
    cursor.execute("DELETE FROM settings WHERE key='welcome_msg'")
    conn.commit()

def parse_channel_input(text):
    """Parse user input: could be numeric ID or a t.me message link."""
    text = text.strip()
    # Try to interpret as integer first (including negative)
    try:
        return int(text)
    except ValueError:
        pass

    # Check for t.me links
    if 't.me/' in text:
        # Pattern for public: t.me/username or t.me/username/123
        # Pattern for private: t.me/c/123456789 or t.me/c/123456789/123
        # We extract the part after t.me/ and before any extra slash
        match = re.search(r't\.me/(?:c/)?([^/?&#]+)', text)
        if match:
            identifier = match.group(1)
            # If it's a private channel (c/ in the original), the identifier is numeric
            if 'c/' in text:
                try:
                    # Private channel link: convert to full channel ID with -100 prefix
                    # The numeric part is the original channel ID without -100
                    orig_id = int(identifier)
                    # Telegram channel IDs are -100 + original_id (e.g., -100123456789)
                    return int(f"-100{orig_id}")
                except ValueError:
                    return None
            else:
                # Public channel: return username as string
                return identifier
    return None

# ================= BOT COMMANDS =================
@app.on_message(filters.command("start") & filters.private)
async def start_command(client, message):
    add_user(message.from_user.id)
    user_states.pop(message.from_user.id, None) # Clear any stuck states
    
    # Get bot username for invite links
    bot_me = await client.get_me()
    bot_username = bot_me.username
    add_channel_url = f"https://t.me/{bot_username}?startchannel=new&admin=post_messages+invite_users"
    add_group_url = f"https://t.me/{bot_username}?startgroup=new&admin=invite_users"
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add to Channel", url=add_channel_url),
         InlineKeyboardButton("👥 Add to Group", url=add_group_url)],
        [InlineKeyboardButton("✅ Accept Pending Requests", callback_data="process_pending"),
         InlineKeyboardButton("❓ Help", callback_data="help_info")]
    ])
    await message.reply("👋 Welcome to the Bot! Use the menu below to manage pending requests.", reply_markup=keyboard)

@app.on_message(filters.command("cancel") & filters.private)
async def cancel_command(client, message):
    user_states.pop(message.from_user.id, None)
    await message.reply("🚫 Current action cancelled.")

# ================= FEATURE 1: AUTO ACCEPT NEW =================
@app.on_chat_join_request()
async def auto_accept_new(client, request): 
    try:
        await client.approve_chat_join_request(request.chat.id, request.from_user.id)
        
        welcome_text = get_welcome_message().replace("{name}", request.from_user.first_name or "there")
        help_markup = InlineKeyboardMarkup([[InlineKeyboardButton("❓ Help", callback_data="help_info")]])
        
        try:
            await client.send_message(request.from_user.id, welcome_text, reply_markup=help_markup)
        except Exception as e:
            print(f"Could not send welcome DM to {request.from_user.id}: {e}")
            
    except Exception as e:
        print(f"Error auto-accepting: {e}")

# ================= ADMIN PANEL =================
@app.on_message(filters.command("admin") & filters.private)
async def admin_panel(client, message):
    if not is_admin(message.from_user.id):
        await message.reply("⛔️ You do not have admin privileges.")
        return
    
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("👮‍♂️ Manage Admins", callback_data="manage_admins"), InlineKeyboardButton("💎 Manage Subs", callback_data="manage_subs")],
        [InlineKeyboardButton("📝 Set Welcome Msg", callback_data="set_welcome"), InlineKeyboardButton("🔄 Default Welcome", callback_data="default_welcome")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="broadcast_msg")],
        [InlineKeyboardButton("📦 Backup DB", callback_data="backup_db"), InlineKeyboardButton("📥 Recover DB", callback_data="recover_db")]
    ])
    await message.reply("🛠 **Admin Panel**\nChoose an option below:", reply_markup=keyboard)

@app.on_callback_query()
async def callback_handler(client, callback_query):
    user_id = callback_query.from_user.id
    data = callback_query.data

    # --- STOP BULK CALLBACK ---
    if data == "stop_bulk":
        bulk_stop_flags[user_id] = True
        await callback_query.answer("⏹️ Stopping bulk process...")
        return

    # --- USER CALLBACKS ---
    if data == "help_info":
        await callback_query.answer()
        help_text = (
            "ℹ️ **Bot Information**\n\n"
            "This bot helps you manage join requests for your channels.\n\n"
            "**Features:**\n"
            "1. **Auto-Accept New Requests**: When you add this bot to a channel with admin rights (invite users permission), it will automatically accept any new join requests and send a welcome message.\n"
            "2. **Bulk Accept/Reject**: You can use the '✅ Accept Pending Requests' button to bulk accept or reject all pending requests in a channel. This requires an active subscription and you need to log in with your Telegram account (the bot will act on your behalf).\n\n"
            "**How to use:**\n"
            "- Add the bot to your channel as an admin with 'Invite Users' permission.\n"
            "- For bulk operations, click the button and follow the steps.\n\n"
            "**Subscription**: Some features require an active subscription. Contact an admin for details."
        )
        await callback_query.message.reply(help_text)
        return

    if data == "process_pending":
        if not is_subscribed(user_id):
            await callback_query.answer("⛔️ This feature requires an active subscription.", show_alert=True)
            return
        
        # Check if user already has a saved session
        cursor.execute("SELECT session_string FROM user_sessions WHERE user_id=?", (user_id,))
        row = cursor.fetchone()
        
        if row:
            user_states[user_id] = "WAITING_CHANNEL_ID"
            user_data[user_id] = {"session_string": row[0]}
            await callback_query.message.reply("✅ Saved login found.\n\nPlease send the **Target Channel ID** (e.g., -100123456789) or a **message link** from the channel (e.g., https://t.me/c/123456789/5 or https://t.me/publicchannel/10):")
        else:
            user_states[user_id] = "WAITING_PHONE"
            await callback_query.message.reply("📱 First time setup: Please send your Telegram Number (including country code, e.g., +123456789):")
        return

    if data in ["action_accept_all", "action_reject_all"]:
        if user_id not in user_data or "channel_ref" not in user_data[user_id]:
            await callback_query.answer("Session expired, please start over.", show_alert=True)
            return
        
        action = "accept" if data == "action_accept_all" else "reject"
        channel_ref = user_data[user_id]["channel_ref"]  # Can be int or str
        delay = user_data[user_id].get("delay", 2)
        session_string = user_data[user_id]["session_string"]
        
        user_states.pop(user_id, None)
        # Initial message with stop button
        stop_button = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop", callback_data="stop_bulk")]])
        await callback_query.message.edit_text(f"🔄 Initializing bulk {action}...\n[□□□□□□□□□□] 0%", reply_markup=stop_button)
        asyncio.create_task(bulk_process_task(session_string, channel_ref, delay, action, callback_query.message, user_id))
        return

    # --- ADMIN CALLBACKS ---
    if not is_admin(user_id):
        await callback_query.answer("Unauthorized.", show_alert=True)
        return

    if data == "manage_admins":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Add Admin", callback_data="add_admin"), InlineKeyboardButton("➖ Remove Admin", callback_data="rem_admin")]])
        await callback_query.message.edit_text("👮‍♂️ **Manage Admins**", reply_markup=kb)
        
    elif data == "manage_subs":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Add Sub", callback_data="add_sub"), InlineKeyboardButton("➖ Remove Sub", callback_data="rem_sub")]])
        await callback_query.message.edit_text("💎 **Manage Subscriptions**", reply_markup=kb)
        
    elif data in ["add_admin", "rem_admin", "add_sub", "rem_sub"]:
        user_states[user_id] = data
        action = data.replace("_", " ").title()
        await callback_query.message.reply(f"Send the User ID to {action}:")

    elif data == "set_welcome":
        user_states[user_id] = "WAITING_WELCOME_MSG"
        await callback_query.message.reply("Send the new welcome message.\n\n💡 *Tip: You can use `{name}` as a placeholder for the user's first name.*")
        
    elif data == "default_welcome":
        reset_welcome_message()
        await callback_query.message.edit_text(f"✅ Welcome message reset to default:\n\n`{DEFAULT_WELCOME}`")
        
    elif data == "broadcast_msg":
        user_states[user_id] = "WAITING_BROADCAST"
        await callback_query.message.reply("📢 Send the message you want to broadcast to all users (Text, Photo, or Video):")

    elif data == "backup_db":
        await backup_database(client, callback_query.message)

    elif data == "recover_db":
        user_states[user_id] = "WAITING_RECOVERY_ZIP"
        await callback_query.message.reply("📥 Please send the `backup.zip` file to recover the database:")

# ================= MESSAGE HANDLER (STATE MACHINE) =================
@app.on_message(filters.private & ~filters.command(["admin", "login", "start", "cancel"]))
async def message_handler(client, message):
    user_id = message.from_user.id
    state = user_states.get(user_id)
    text = message.text

    if not state:
        return

    # --- ADMIN STATES ---
    if state == "add_admin":
        try:
            cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (int(text),))
            conn.commit()
            await message.reply(f"✅ Admin {text} added.")
        except ValueError:
            await message.reply("❌ Invalid User ID.")
        del user_states[user_id]
        
    elif state == "rem_admin":
        try:
            cursor.execute("DELETE FROM admins WHERE user_id=?", (int(text),))
            conn.commit()
            await message.reply(f"✅ Admin {text} removed.")
        except ValueError:
            await message.reply("❌ Invalid User ID.")
        del user_states[user_id]

    elif state == "add_sub":
        try:
            user_states[user_id] = f"WAITING_DAYS_{int(text)}"
            await message.reply("How many days should this subscription last?")
        except ValueError:
            await message.reply("❌ Invalid User ID.")
            del user_states[user_id]
        
    elif state and state.startswith("WAITING_DAYS_"):
        target_id = int(state.split("_")[-1])
        try:
            days = int(text)
            expiry = (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("INSERT OR REPLACE INTO subscriptions (user_id, expiry_date) VALUES (?, ?)", (target_id, expiry))
            conn.commit()
            await message.reply(f"✅ User {target_id} subscribed for {days} days.")
        except ValueError:
            await message.reply("❌ Please send a valid number of days.")
        del user_states[user_id]

    elif state == "rem_sub":
        try:
            cursor.execute("DELETE FROM subscriptions WHERE user_id=?", (int(text),))
            conn.commit()
            await message.reply(f"✅ Subscription for {text} removed.")
        except ValueError:
            await message.reply("❌ Invalid User ID.")
        del user_states[user_id]

    elif state == "WAITING_WELCOME_MSG":
        set_welcome_message(text)
        await message.reply(f"✅ Welcome message updated successfully to:\n\n{text}")
        del user_states[user_id]

    elif state == "WAITING_BROADCAST":
        cursor.execute("SELECT user_id FROM users")
        users = cursor.fetchall()
        del user_states[user_id]
        success, failed = 0, 0
        
        msg = await message.reply("📢 Broadcasting in progress...")
        for u in users:
            try:
                await message.copy(u[0])
                success += 1
                await asyncio.sleep(0.05)
            except:
                failed += 1
        await msg.edit_text(f"✅ Broadcast Complete!\n\nSent: {success}\nFailed: {failed}")

    elif state == "WAITING_RECOVERY_ZIP":
        if message.document and message.document.file_name.endswith('.zip'):
            await recover_database(client, message)
            del user_states[user_id]
        else:
            await message.reply("❌ Please send a valid .zip file.")

    # --- USERBOT LOGIN & BULK STATES ---
    elif state == "WAITING_PHONE":
        phone = text
        await message.reply("⏳ Requesting OTP from Telegram...")
        
        user_client = Client(f"session_{user_id}", api_id=API_ID, api_hash=API_HASH, in_memory=True)
        await user_client.connect()
        
        try:
            sent_code = await user_client.send_code(phone)
            login_data[user_id] = {"phone": phone, "phone_code_hash": sent_code.phone_code_hash}
            user_clients[user_id] = user_client
            user_states[user_id] = "WAITING_OTP"
            await message.reply("📩 OTP Sent!\n\nPlease send the OTP with spaces to avoid Telegram blocking the bot.\nFormat: `1 2 3 4 5`")
        except Exception as e:
            await message.reply(f"❌ Failed to send code: {e}")
            del user_states[user_id]

    elif state == "WAITING_OTP":
        otp = text.replace(" ", "") 
        data = login_data[user_id]
        user_client = user_clients[user_id]
        
        try:
            await user_client.sign_in(data["phone"], data["phone_code_hash"], otp)
            await finalize_login(user_id, user_client, message)
        except SessionPasswordNeeded:
            user_states[user_id] = "WAITING_2FA"
            await message.reply("🔐 Two-Step Verification is enabled. Please send your password:")
        except Exception as e:
            await message.reply(f"❌ Login failed: {e}")
            del user_states[user_id]

    elif state == "WAITING_2FA":
        user_client = user_clients[user_id]
        try:
            await user_client.check_password(text)
            await finalize_login(user_id, user_client, message)
        except Exception as e:
            await message.reply(f"❌ Wrong password: {e}")

    elif state == "WAITING_CHANNEL_ID":
        # Parse input: could be numeric ID or message link
        channel_ref = parse_channel_input(text)
        if channel_ref is None:
            await message.reply("❌ Invalid input. Please send a valid numeric Channel ID or a t.me message link.")
            return
        
        user_data[user_id]["channel_ref"] = channel_ref
        user_states[user_id] = "WAITING_DELAY"
        await message.reply("⏱ Send the delay in seconds between each action (e.g., 2):")

    elif state == "WAITING_DELAY":
        try:
            user_data[user_id]["delay"] = float(text)
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Accept All", callback_data="action_accept_all")],
                [InlineKeyboardButton("❌ Reject All", callback_data="action_reject_all")]
            ])
            await message.reply("⚙️ Setup complete! What would you like to do?", reply_markup=kb)
            user_states.pop(user_id, None) # Clear state, waiting for callback
        except ValueError:
            await message.reply("❌ Invalid delay. Please send a number.")


# ================= INTERNAL FUNCTIONS =================
async def finalize_login(user_id, user_client, message):
    # Export and save session string so user doesn't have to login again
    session_string = await user_client.export_session_string()
    cursor.execute("INSERT OR REPLACE INTO user_sessions (user_id, session_string) VALUES (?, ?)", (user_id, session_string))
    conn.commit()
    await user_client.disconnect()
    
    user_states[user_id] = "WAITING_CHANNEL_ID"
    user_data[user_id] = {"session_string": session_string}
    await message.reply("✅ Login Successful & Saved!\n\nNow, send the Target Channel ID (e.g., -100123456789) or a message link from the channel:")

async def bulk_process_task(session_string, channel_ref, delay, action, progress_msg, user_id):
    user_client = Client("temp_session", session_string=session_string, in_memory=True)
    await user_client.connect()
    
    # Initialize stop flag
    bulk_stop_flags[user_id] = False
    stop_button = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop", callback_data="stop_bulk")]])
    
    try:
        # Small delay to ensure connection is stable
        await asyncio.sleep(1)
        
        # FIX 1: Fetch dialogs to populate peer cache (resolves "Peer id invalid")
        try:
            # Get a limited number of dialogs to populate cache without heavy load
            async for _ in user_client.get_dialogs(limit=5):
                pass  # Just iterating a few dialogs loads them into cache
        except Exception as e:
            print(f"Dialog fetch warning: {e}")
        
        # Resolve the channel using channel_ref
        try:
            # If channel_ref is an integer, it might be a full channel ID or a private link ID
            if isinstance(channel_ref, int):
                # Attempt to get chat to cache peer
                await user_client.get_chat(channel_ref)
            else:
                # It's a username (string)
                await user_client.get_chat(channel_ref)
        except Exception as e:
            await progress_msg.edit_text(
                f"❌ Cannot access channel: {e}\n\n"
                "Make sure:\n"
                "1. The channel ID/link is correct.\n"
                "2. Your account is an admin of that channel with 'Invite Users' permission.\n"
                "3. The channel is not private or you have joined it.",
                reply_markup=stop_button
            )
            return
        
        processed = 0
        animation_frames = ["[■□□□□□□□□□]", "[■■□□□□□□□□]", "[■■■□□□□□□□]", "[■■■■□□□□□□]", "[■■■■■■■■■■]"]
        
        # Use high-level method to iterate over all pending requests
        async for req in user_client.get_chat_join_requests(channel_ref):
            # Check for stop flag
            if bulk_stop_flags.get(user_id, False):
                await progress_msg.edit_text(f"⏹️ **Stopped by user.**\n✅ Processed: {processed} requests.", reply_markup=None)
                return
            
            try:
                # FIX 2: Correct attribute is req.user.id, not req.user_id
                if action == "accept":
                    await user_client.approve_chat_join_request(channel_ref, req.user.id)
                else:
                    await user_client.decline_chat_join_request(channel_ref, req.user.id)
                    
                processed += 1
                
                if processed % 10 == 0:
                    frame = animation_frames[(processed // 10) % len(animation_frames)]
                    action_text = "Accepting" if action == "accept" else "Rejecting"
                    await progress_msg.edit_text(f"🔄 **{action_text} Requests...**\n{frame}\n✅ Processed: {processed}", reply_markup=stop_button)
                
                await asyncio.sleep(delay)
                
            except FloodWait as e:
                await progress_msg.edit_text(f"⚠️ Telegram rate limit hit. Sleeping for {e.value} seconds...", reply_markup=stop_button)
                await asyncio.sleep(e.value)
            except Exception as e:
                await progress_msg.edit_text(f"⚠️ Error processing user {req.user.id}: {e}", reply_markup=stop_button)
                continue
                
        await progress_msg.edit_text(f"🎉 **Finished!**\n✅ Total {action.title()}ed: {processed}", reply_markup=None)
        
    except PeerIdInvalid:
        await progress_msg.edit_text(
            "❌ **Peer ID Invalid**\n\n"
            "This usually means:\n"
            "1. The channel ID is incorrect.\n"
            "2. Your account is not an admin of that channel.\n"
            "3. The channel is private and your account hasn't joined.\n\n"
            "Please verify you are an admin in that channel with 'Invite Users' permission and try again.",
            reply_markup=stop_button
        )
    except ChannelPrivate:
        await progress_msg.edit_text(
            "❌ **Channel Private**\n\n"
            "Your account cannot access this channel. Make sure you are an admin and have joined the channel.",
            reply_markup=stop_button
        )
    except Exception as e:
        await progress_msg.edit_text(f"❌ Error during bulk {action}: {e}", reply_markup=stop_button)
    finally:
        # Clean up stop flag
        bulk_stop_flags.pop(user_id, None)
        await user_client.disconnect()

async def backup_database(client, message):
    cursor.execute("SELECT * FROM subscriptions")
    subs = cursor.fetchall()
    cursor.execute("SELECT * FROM users")
    users = cursor.fetchall()
    
    data = {"subscriptions": subs, "users": users}
    json_data = json.dumps(data, indent=4)
    
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        zip_file.writestr("backup.json", json_data)
    
    zip_buffer.name = "backup.zip"
    await message.reply_document(zip_buffer, caption="📦 **Database Backup**\nKeep this file safe. You can use it to recover subscriptions and users.")

async def recover_database(client, message):
    file_path = await message.download()
    try:
        with zipfile.ZipFile(file_path, 'r') as zip_ref:
            with zip_ref.open('backup.json') as f:
                data = json.load(f)
                
                # Recover subscriptions
                for sub in data.get('subscriptions', []):
                    cursor.execute("INSERT OR REPLACE INTO subscriptions (user_id, expiry_date) VALUES (?, ?)", (sub[0], sub[1]))
                
                # Recover users
                for u in data.get('users', []):
                    cursor.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (u[0],))
                    
        conn.commit()
        await message.reply("✅ **Recovery Successful!** All users and subscriptions have been restored.")
    except Exception as e:
        await message.reply(f"❌ **Recovery Failed:** {e}")
    finally:
        os.remove(file_path)

# ================= START BOT =================
if __name__ == "__main__":
    print("Bot is running...")
    app.run()