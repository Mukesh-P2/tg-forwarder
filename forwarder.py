import asyncio
import os
from datetime import datetime
import gspread
from google.oauth2.service_account import Credentials
from telethon import TelegramClient
from telethon.tl.types import MessageMediaDocument, MessageMediaWebPage
from telethon.errors.rpcerrorlist import FloodWaitError
import logging
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
logging.getLogger('telethon').setLevel(logging.WARNING)

# ── Configuration (loaded from environment — see .env.example) ──
API_ID                 = int(os.environ['TG_API_ID'])
API_HASH               = os.environ['TG_API_HASH']
ERROR_LOG_CHANNEL      = int(os.environ.get('ERROR_LOG_CHANNEL', '0'))
SHEET_ID               = os.environ['SHEET_ID']
CREDENTIALS_FILE       = os.environ.get('CREDENTIALS_FILE', 'credentials.json')

DELAY_BETWEEN_MESSAGES = 2
DELAY_BETWEEN_CHANNELS = 2
DELAY_BETWEEN_PARTS    = 1
DELAY_AFTER_MEDIA      = 1
MAX_SEND_RETRIES       = 3
MAX_CONNECT_RETRIES    = 5
PROGRESS_SAVE_EVERY    = 20
MAX_CAPTION_LENGTH     = 1020
MAX_MESSAGE_LENGTH     = 4000
# ──────────────────────────────────────────────────────────


def get_sheet():
    creds = Credentials.from_service_account_file(
        CREDENTIALS_FILE,
        scopes=[
            'https://spreadsheets.google.com/feeds',
            'https://www.googleapis.com/auth/drive'
        ]
    )
    client = gspread.authorize(creds)
    return client.open_by_key(SHEET_ID).sheet1


class TelegramForwarder:
    def __init__(self, api_id, api_hash, session_name='forwarder_session'):
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_name = session_name
        self.client = TelegramClient(session_name, api_id, api_hash)
        self.sheet = get_sheet()
        self.progress_data = {}
        self.row_index_map = {}

    def now_str(self):
        return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    def load_progress(self):
        logger.info("Loading progress from Google Sheets...")
        records = self.sheet.get_all_records()
        self.row_index_map = {}
        self.progress_data = {}
        for i, row in enumerate(records, start=2):
            cid = str(row['channel_id'])
            self.progress_data[cid] = int(row['last_message_id'] or 0)
            self.row_index_map[cid] = i
        logger.info(f"Loaded {len(self.progress_data)} channels from sheet")

    def load_channel_mappings(self):
        logger.info("Loading channel mappings from Google Sheets...")
        records = self.sheet.get_all_records()
        mappings = []
        for row in records:
            source_id = str(row['channel_id'])
            target_id = str(row['target_id'])
            status = str(row.get('status', ''))
            if source_id and target_id:
                mappings.append((source_id, target_id, status))
        logger.info(f"Loaded {len(mappings)} channel mappings from sheet")
        return mappings

    def save_progress(self, channel_id, last_message_id=None, status=None, status_reason=None):
        try:
            cid = str(channel_id)
            if cid not in self.row_index_map:
                logger.warning(f"Channel {cid} not found in sheet, skipping save")
                return

            row_num = self.row_index_map[cid]
            updates = {}

            if last_message_id is not None:
                updates['E'] = last_message_id
                updates['F'] = self.now_str()
                if status is not None:
                    updates['G'] = status
                if status_reason is not None:
                    updates['H'] = status_reason
            else:
                if status is not None:
                    updates['G'] = status
                if status_reason is not None:
                    updates['H'] = status_reason

            if updates:
                logger.info(f"Saving to sheet row {row_num}: {updates}")
                for col, val in updates.items():
                    col_num = ord(col) - ord('A') + 1
                    self.sheet.update_cell(row_num, col_num, val)

        except Exception as e:
            logger.error(f"Failed to save progress to sheet: {e}")

    async def ensure_connection(self):
        retry_delay = 10
        for attempt in range(MAX_CONNECT_RETRIES):
            try:
                if not self.client.is_connected():
                    logger.warning(f"Reconnecting (attempt {attempt + 1}/{MAX_CONNECT_RETRIES})")
                    await self.client.connect()
                await self.client.get_me()
                return True
            except Exception as e:
                logger.error(f"Connection attempt {attempt + 1} failed: {e}")
                if attempt < MAX_CONNECT_RETRIES - 1:
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2
        return False

    async def send_with_retry(self, send_func, *args, **kwargs):
        last_exception = None
        base_delay = 5

        for attempt in range(MAX_SEND_RETRIES):
            try:
                if not await self.ensure_connection():
                    raise ConnectionError("Failed to establish connection after retries")
                return await send_func(*args, **kwargs)

            except FloodWaitError as e:
                logger.warning(f"Rate limited, waiting {e.seconds}s...")
                await asyncio.sleep(e.seconds)
                last_exception = e
                continue

            except (OSError, ConnectionResetError, ConnectionAbortedError) as e:
                logger.warning(f"Connection error (attempt {attempt + 1}/{MAX_SEND_RETRIES}): {e}")
                last_exception = e
                if attempt < MAX_SEND_RETRIES - 1:
                    await asyncio.sleep(base_delay * (attempt + 1))
                    continue

            except Exception as e:
                err_str = str(e).lower()
                if any(kw in err_str for kw in ("disconnected", "connection", "network", "timeout")):
                    logger.warning(f"Network issue (attempt {attempt + 1}/{MAX_SEND_RETRIES}): {e}")
                    last_exception = e
                    if attempt < MAX_SEND_RETRIES - 1:
                        await asyncio.sleep(base_delay * (attempt + 1))
                        continue
                raise

        raise ConnectionError(f"Send failed after {MAX_SEND_RETRIES} attempts. Last: {last_exception}")

    async def report_error(self, source_entity, target_entity, message, error: Exception):
        try:
            source_title = getattr(source_entity, 'title', str(source_entity))
            target_title = getattr(target_entity, 'title', str(target_entity))
            source_id = getattr(source_entity, 'id', None)
            msg_link = f"https://t.me/c/{source_id}/{message.id}" if source_id else "N/A"

            report = (
                f"⚠️ **Forward Failed — Channel Halted**\n\n"
                f"**Source:** {source_title}\n"
                f"**Target:** {target_title}\n"
                f"**Message ID:** `{message.id}`\n"
                f"**Message Link:** {msg_link}\n\n"
                f"**Error:**\n`{str(error)}`\n\n"
                f"_Halting this channel pair and moving to next._"
            )

            await self.client.send_message(ERROR_LOG_CHANNEL, report, parse_mode='md')
            logger.info(f"Error report sent to log channel for message {message.id}")

        except Exception as report_err:
            logger.error(f"Failed to send error report: {report_err}")

    async def get_channel_entity(self, channel_id):
        try:
            if isinstance(channel_id, str) and channel_id.startswith('@'):
                return await self.client.get_entity(channel_id)
            elif isinstance(channel_id, int) or str(channel_id).lstrip('-').isdigit():
                return await self.client.get_entity(int(channel_id))
            else:
                return await self.client.get_entity(channel_id)
        except Exception as e:
            logger.error(f"Failed to get entity for {channel_id}: {e}")
            return None

    def truncate_caption(self, text, max_length=MAX_CAPTION_LENGTH):
        if not text or len(text) <= max_length:
            return text
        truncated = text[:max_length]
        for delimiter in ['. ', '.\n', '! ', '!\n', '? ', '?\n']:
            last_delimiter = truncated.rfind(delimiter)
            if last_delimiter > max_length * 0.7:
                return truncated[:last_delimiter + 1]
        last_space = truncated.rfind(' ')
        if last_space > max_length * 0.8:
            return truncated[:last_space] + "..."
        return truncated[:max_length - 3] + "..."

    async def send_long_text(self, target_channel, text, max_length=MAX_MESSAGE_LENGTH):
        if len(text) <= max_length:
            await self.send_with_retry(self.client.send_message, target_channel, text)
            return

        parts = []
        remaining = text
        while remaining:
            if len(remaining) <= max_length:
                parts.append(remaining)
                break
            chunk = remaining[:max_length]
            split_point = max_length
            for delimiter in ['\n\n', '\n', '. ', '! ', '? ']:
                last_delimiter = chunk.rfind(delimiter)
                if last_delimiter > max_length * 0.7:
                    split_point = last_delimiter + len(delimiter)
                    break
            parts.append(remaining[:split_point])
            remaining = remaining[split_point:].lstrip()

        total = len(parts)
        for i, part in enumerate(parts):
            label = f"[Part {i + 1}/{total}]\n" if total > 1 else ""
            await self.send_with_retry(self.client.send_message, target_channel, f"{label}{part}")
            if i < total - 1:
                await asyncio.sleep(DELAY_BETWEEN_PARTS)

    async def forward_message_content(self, message, target_channel):
        # Sticker — skip silently
        if message.media and isinstance(message.media, MessageMediaDocument):
            doc = message.media.document
            if doc:
                is_sticker = (
                    getattr(doc, 'mime_type', '') == 'application/x-tgsticker'
                    or any(hasattr(a, 'stickerset') for a in getattr(doc, 'attributes', []))
                )
                if is_sticker:
                    logger.info(f"Skipping sticker message {message.id}")
                    return 'skipped'

        UNSENDABLE = ('PaidMedia', 'Story', 'Giveaway', 'GiveawayResults', 'Unsupported', 'Dice', 'Game', 'Invoice')
        media_type = type(message.media).__name__ if message.media else ''
        if any(t in media_type for t in UNSENDABLE):
            logger.info(f"Skipping unsendable media message {message.id} ({media_type})")
            return 'skipped'

        if message.media and isinstance(message.media, MessageMediaWebPage):
            if message.text:
                await self.send_long_text(target_channel, message.text)
                logger.info(f"Sent webpage message {message.id} as text")
                return 'sent'
            return 'skipped'

        if message.media:
            original_caption = message.text or ""
            caption = self.truncate_caption(original_caption) if len(original_caption) > MAX_CAPTION_LENGTH else original_caption
            remaining_text = original_caption[len(caption):].strip() if len(original_caption) > MAX_CAPTION_LENGTH else ""

            await self.send_with_retry(
                self.client.send_file,
                target_channel,
                message.media,
                caption=caption
            )
            logger.info(f"Sent media message {message.id}")

            if remaining_text:
                await asyncio.sleep(DELAY_AFTER_MEDIA)
                await self.send_long_text(target_channel, remaining_text)

            return 'sent'

        if message.text:
            await self.send_long_text(target_channel, message.text)
            logger.info(f"Sent text message {message.id}")
            return 'sent'

        return 'skipped'

    async def forward_from_channel(self, source_channel_id, target_channel_id):
        source_entity = await self.get_channel_entity(source_channel_id)
        target_entity = await self.get_channel_entity(target_channel_id)

        if not source_entity or not target_entity:
            failed_id = source_channel_id if not source_entity else target_channel_id
            reason = f"Could not resolve channel: {failed_id}"
            logger.error(reason)
            self.save_progress(source_channel_id, status='Error', status_reason=reason)
            try:
                await self.client.send_message(
                    ERROR_LOG_CHANNEL,
                    f"⚠️ **Could Not Resolve Channel**\n\n"
                    f"**Channel ID:** `{failed_id}`\n"
                    f"**Pair:** `{source_channel_id}` → `{target_channel_id}`\n\n"
                    f"_Skipping this pair entirely._",
                    parse_mode='md'
                )
            except Exception:
                pass
            return

        source_id_str = str(source_channel_id)
        last_message_id = self.progress_data.get(source_id_str, 0)

        logger.info(f"Forwarding: {source_entity.title} → {target_entity.title}")
        logger.info(f"Resuming from message ID: {last_message_id}")

        # Peek — check if any new messages exist
        first_new = None
        async for msg in self.client.iter_messages(source_entity, min_id=last_message_id, limit=1):
            first_new = msg

        if first_new is None:
            logger.info(f"No new messages in {source_entity.title}, skipping")
            return

        self.save_progress(source_id_str, status='In Progress', status_reason='')

        sent_count = 0
        skipped_count = 0

        async for message in self.client.iter_messages(
            source_entity,
            min_id=last_message_id,
            reverse=True,
            limit=None
        ):
            try:
                result = await self.forward_message_content(message, target_entity)

                if result == 'sent':
                    sent_count += 1
                    await asyncio.sleep(DELAY_BETWEEN_MESSAGES)
                else:
                    skipped_count += 1

                # Always track locally
                self.progress_data[source_id_str] = message.id

                # Save to sheet every PROGRESS_SAVE_EVERY messages
                total_count = sent_count + skipped_count
                if total_count > 0 and total_count % PROGRESS_SAVE_EVERY == 0:
                    self.save_progress(
                        source_id_str,
                        last_message_id=message.id,
                        status='In Progress'
                    )

            except Exception as e:
                error_str = f"Halted at msg {message.id}: {str(e)}"
                await self.report_error(source_entity, target_entity, message, e)
                self.save_progress(
                    source_id_str,
                    last_message_id=message.id,
                    status='Halted',
                    status_reason=error_str
                )
                logger.error(f"Halting {source_entity.title} → {target_entity.title} at message {message.id}: {e}")
                await asyncio.sleep(DELAY_BETWEEN_CHANNELS)
                return

        self.save_progress(
            source_id_str,
            last_message_id=self.progress_data.get(source_id_str),
            status='Completed',
            status_reason=f"Done — Sent: {sent_count}, Skipped: {skipped_count}"
        )
        logger.info(f"Done — Sent: {sent_count}, Skipped: {skipped_count}")

    async def forward_from_multiple_channels(self, channel_mappings):
        await self.client.start()
        for source_id, target_id, status in channel_mappings:
            logger.info(f"Starting: {source_id} → {target_id}")
            await self.forward_from_channel(source_id, target_id)

    async def run(self):
        self.load_progress()
        channel_mappings = self.load_channel_mappings()
        async with self.client:
            await self.forward_from_multiple_channels(channel_mappings)


async def main():
    forwarder = TelegramForwarder(API_ID, API_HASH)
    await forwarder.run()


if __name__ == '__main__':
    asyncio.run(main())
