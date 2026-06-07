TELEGRAM_TOKEN = '8905289016:AAHk9YHu5LNWo5bC54PsVvGZJKzqYGjcoZQ'
YOUTUBE_API_KEY = 'AIzaSyDIbZUIk-yMxO9rWRoJxh2fnzaxwnfWTmE'

import logging, re, time, asyncio
from telegram.error import NetworkError
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, filters, ContextTypes
import googleapiclient.discovery
from googleapiclient.errors import HttpError

logging.basicConfig(level=logging.INFO)

def retry_request(func, *args, max_retries=3, **kwargs):
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except HttpError as e:
            if e.resp.status < 500:
                raise
            logging.warning(f"YouTube API attempt {attempt} failed ({e}). Retrying...")
        except Exception as e:
            logging.warning(f"Attempt {attempt} failed ({e}). Retrying...")
        time.sleep(2 ** attempt)
    return func(*args, **kwargs)

class YouTubeCommentBot:
    def __init__(self):
        self.youtube = googleapiclient.discovery.build("youtube", "v3", developerKey=YOUTUBE_API_KEY)
        self.sessions = {}

    def extract_video_id(self, url):
        patterns = [r'(?:youtube\.com\/watch\?v=)([\w-]+)', r'(?:youtu\.be\/)([\w-]+)',
                    r'(?:youtube\.com\/embed\/)([\w-]+)', r'(?:youtube\.com\/shorts\/)([\w-]+)']
        for pattern in patterns:
            match = re.search(pattern, url)
            if match: return match.group(1)
        return None

    async def fetch_page(self, video_id, page_token=None, max_results=100):
        def _do_request():
            request = self.youtube.commentThreads().list(
                part="snippet",
                videoId=video_id,
                maxResults=max_results,
                pageToken=page_token,
                textFormat="plainText",
                order="time"
            )
            return request.execute()

        response = retry_request(_do_request)

        comments_data = []
        for item in response.get('items', []):
            comment = item['snippet']['topLevelComment']['snippet']
            clean_name = comment['authorDisplayName'].lstrip('@')
            comments_data.append({
                'username': clean_name,
                'comment': comment['textDisplay'][:100],
                'likes': comment['likeCount']
            })
        next_page = response.get('nextPageToken')
        return comments_data, next_page

    def format_usernames(self, comments):
        return '\n'.join([f"@{c['username']}" for c in comments])

    def format_detailed(self, comments):
        lines = []
        for c in comments:
            lines.append(f"@{c['username']}")
            lines.append(f"   💬 {c['comment']}")
            lines.append(f"   👍 {c['likes']} likes\n")
        return '\n'.join(lines)

yt_bot = YouTubeCommentBot()

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎥 YouTube Comment Username Extractor\n\n"
        "Send a YouTube link to start fetching usernames.\n"
        "/format – Switch between simple / detailed output.\n\n"
        "After the first batch, tap 'Load 100 more' to get the next page!\n"
        "Duplicates are automatically skipped."
    )

async def format_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[
        InlineKeyboardButton("📝 Simple List", callback_data='fmt_simple'),
        InlineKeyboardButton("📊 Detailed", callback_data='fmt_detailed')
    ]]
    await update.message.reply_text("Choose output format:", reply_markup=InlineKeyboardMarkup(keyboard))

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id

    if data.startswith('fmt_'):
        fmt = 'simple' if data == 'fmt_simple' else 'detailed'
        if user_id not in yt_bot.sessions:
            yt_bot.sessions[user_id] = {}
        yt_bot.sessions[user_id]['format'] = fmt
        name = 'Simple' if fmt == 'simple' else 'Detailed'
        await query.edit_message_text(f"✅ Format set to: {name}")
        return

    if data == 'load_more':
        session = yt_bot.sessions.get(user_id)
        if not session or 'video_id' not in session or 'next_page_token' not in session:
            await query.edit_message_text("⚠️ No previous video found. Send a YouTube link first.")
            return

        video_id = session['video_id']
        page_token = session['next_page_token']
        if page_token is None:
            await query.edit_message_text("✅ No more comments to load for this video.")
            return

        await query.edit_message_text("⏳ Fetching next 100 comments...")
        try:
            comments, next_token = await yt_bot.fetch_page(video_id, page_token, 100)
            if not comments:
                await query.edit_message_text("✅ No more comments found.")
                session['next_page_token'] = None
                return

            seen = session.setdefault('seen_usernames', set())
            new_comments = []
            for c in comments:
                if c['username'] not in seen:
                    seen.add(c['username'])
                    new_comments.append(c)

            session['next_page_token'] = next_token
            session['total_fetched'] = len(seen)

            if not new_comments:
                await query.edit_message_text("✅ No new unique usernames in this page.")
                return

            fmt = session.get('format', 'simple')
            formatted = yt_bot.format_usernames(new_comments) if fmt == 'simple' else yt_bot.format_detailed(new_comments)
            header = f"📊 +{len(new_comments)} unique (total: {session['total_fetched']}):\n\n"

            keyboard = []
            if next_token:
                keyboard.append([InlineKeyboardButton("➕ Load 100 more", callback_data='load_more')])
            reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None

            full_text = header + formatted
            if len(full_text) > 3500:
                parts = [full_text[i:i+3500] for i in range(0, len(full_text), 3500)]
                await query.edit_message_text(parts[0], reply_markup=reply_markup)
                for part in parts[1:]:
                    await query.message.reply_text(part)
            else:
                await query.edit_message_text(full_text, reply_markup=reply_markup)

        except Exception as e:
            logging.error(f"Load more error: {e}")
            await query.edit_message_text("❌ Failed to load more comments. Try again later.")

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    user_id = update.message.from_user.id

    video_id = yt_bot.extract_video_id(text)
    if not video_id:
        await update.message.reply_text("❌ Please send a valid YouTube link.")
        return

    yt_bot.sessions[user_id] = {
        'video_id': video_id,
        'next_page_token': None,
        'total_fetched': 0,
        'format': 'simple',
        'seen_usernames': set()
    }

    msg = await update.message.reply_text("⏳ Fetching first 100 comments...")
    try:
        comments, next_token = await yt_bot.fetch_page(video_id, page_token=None, max_results=100)
        if not comments:
            await msg.edit_text("📭 No comments found for this video.")
            return

        session = yt_bot.sessions[user_id]
        seen = session['seen_usernames']
        new_comments = []
        for c in comments:
            if c['username'] not in seen:
                seen.add(c['username'])
                new_comments.append(c)

        session['next_page_token'] = next_token
        session['total_fetched'] = len(seen)

        if not new_comments:
            await msg.edit_text("📭 No unique usernames found in the first 100 comments.")
            return

        fmt = session.get('format', 'simple')
        formatted = yt_bot.format_usernames(new_comments) if fmt == 'simple' else yt_bot.format_detailed(new_comments)
        header = f"📊 {len(new_comments)} unique usernames:\n\n"

        keyboard = []
        if next_token:
            keyboard.append([InlineKeyboardButton("➕ Load 100 more", callback_data='load_more')])
        reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None

        full_text = header + formatted
        if len(full_text) > 3500:
            parts = [full_text[i:i+3500] for i in range(0, len(full_text), 3500)]
            await msg.edit_text(parts[0], reply_markup=reply_markup)
            for part in parts[1:]:
                await update.message.reply_text(part)
        else:
            await msg.edit_text(full_text, reply_markup=reply_markup)

    except Exception as e:
        logging.error(f"Initial fetch error: {e}")
        await msg.edit_text("❌ Couldn't fetch comments. Try another video.")

def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("format", format_command))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    print("Bot running on Render (no proxy issues)!")
    app.run_polling()

if __name__ == '__main__':
    main()
