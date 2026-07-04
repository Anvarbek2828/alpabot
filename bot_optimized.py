"""
Instagram & YouTube Downloader Bot
Optimized, production-ready implementation
"""

from __future__ import annotations

import os
import re
import time
import random
import tempfile
import shutil
import logging
import asyncio
import functools
from typing import Optional, List, Dict, Any, Callable, Union
from dataclasses import dataclass, field
from urllib.parse import urlparse
from contextlib import contextmanager
from pathlib import Path

import instaloader
import yt_dlp
import httpx
import telebot
from telebot import types
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

# ============================================================================
# CONFIGURATION
# ============================================================================

@dataclass(frozen=True)
class Config:
    """Application configuration loaded from environment variables."""
    TOKEN: str = field(default_factory=lambda: os.getenv("BOT_TOKEN", ""))
    FFMPEG_PATH: str = field(default_factory=lambda: shutil.which('ffmpeg') or 'ffmpeg')
    MAX_PLAYLIST_ITEMS: int = 20
    MAX_FILE_SIZE_MB: int = 2000
    MAX_PHOTO_SIZE_MB: int = 50
    MAX_AUDIO_SIZE_MB: int = 50
    DOWNLOAD_TIMEOUT: int = 300
    REQUEST_TIMEOUT: int = 15
    MAX_RETRIES: int = 3
    RETRY_DELAY_BASE: float = 2.0
    RATE_LIMIT_SECONDS: float = 1.5
    LOG_LEVEL: str = "INFO"

    # Instagram settings
    INSTAGRAM_MAX_CONNECTION_ATTEMPTS: int = 3
    INSTAGRAM_REQUEST_TIMEOUT: int = 15

    # YouTube settings
    YOUTUBE_VIDEO_FORMAT: str = "best[ext=mp4][filesize<2000M]"
    YOUTUBE_AUDIO_QUALITY: str = "96"

    def validate(self) -> None:
        """Validate critical configuration values."""
        if not self.TOKEN:
            raise ValueError("BOT_TOKEN environment variable is required")
        if not self.FFMPEG_PATH:
            logging.warning("ffmpeg not found. Audio downloads will not work.")


# ============================================================================
# CUSTOM EXCEPTIONS
# ============================================================================

class BotError(Exception):
    """Base exception for bot errors."""
    def __init__(self, message: str, user_message: Optional[str] = None):
        super().__init__(message)
        self.user_message = user_message or message

class ValidationError(BotError):
    """Raised when input validation fails."""
    pass

class DownloadError(BotError):
    """Raised when download fails."""
    pass

class RateLimitError(BotError):
    """Raised when rate limited."""
    pass

class FileSizeError(BotError):
    """Raised when file exceeds size limits."""
    pass


# ============================================================================
# LOGGING SETUP
# ============================================================================

def setup_logging(level: str = "INFO") -> logging.Logger:
    """Configure structured logging."""
    logging.basicConfig(
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        level=getattr(logging, level.upper(), logging.INFO),
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler("bot.log", encoding="utf-8")
        ]
    )
    return logging.getLogger(__name__)


# ============================================================================
# DECORATORS
# ============================================================================

def rate_limit(seconds: float = 1.5):
    """Rate limit decorator for message handlers."""
    last_call: Dict[int, float] = {}

    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(message, *args, **kwargs):
            chat_id = message.chat.id
            current_time = time.time()
            if chat_id in last_call:
                elapsed = current_time - last_call[chat_id]
                if elapsed < seconds:
                    return
            last_call[chat_id] = current_time
            return func(message, *args, **kwargs)
        return wrapper
    return decorator


def retry_on_error(max_retries: int = 3, delay_base: float = 2.0):
    """Retry decorator with exponential backoff."""
    def decorator(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_retries):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    if attempt == max_retries - 1:
                        raise
                    wait = delay_base * (2 ** attempt) + random.uniform(0, 1)
                    logging.getLogger(__name__).warning(
                        f"Attempt {attempt + 1} failed: {e}. Retrying in {wait:.1f}s..."
                    )
                    time.sleep(wait)
            return None
        return wrapper
    return decorator


def handle_errors(func: Callable) -> Callable:
    """Global error handler decorator for bot handlers."""
    @functools.wraps(func)
    def wrapper(message, *args, **kwargs):
        try:
            return func(message, *args, **kwargs)
        except ValidationError as e:
            bot = kwargs.get('bot') or (message.bot if hasattr(message, 'bot') else None)
            if bot:
                bot.reply_to(message, f"⚠️ {e.user_message}")
        except DownloadError as e:
            bot = kwargs.get('bot') or (message.bot if hasattr(message, 'bot') else None)
            if bot:
                bot.reply_to(message, f"❌ {e.user_message}")
        except Exception as e:
            logger = logging.getLogger(__name__)
            logger.exception(f"Unexpected error in {func.__name__}: {e}")
            bot = kwargs.get('bot') or (message.bot if hasattr(message, 'bot') else None)
            if bot:
                bot.reply_to(
                    message,
                    "❌ Kutilmagan xato yuz berdi. Iltimos, keyinroq qayta urinib ko'ring."
                )
    return wrapper


# ============================================================================
# URL VALIDATORS
# ============================================================================

class URLValidator:
    """Validates and parses social media URLs."""

    INSTAGRAM_PATTERNS = [
        re.compile(r'https?://(?:www\.)?instagram\.com/(p|reel|tv)/([A-Za-z0-9_-]+)'),
        re.compile(r'https?://(?:www\.)?instagram\.com/share/reel/([A-Za-z0-9_-]+)'),
    ]

    YOUTUBE_PATTERN = re.compile(
        r'https?://(?:www\.)?(?:youtube\.com|youtu\.be)/'
        r'(?:watch\?v=|shorts/|playlist\?list=|embed/|live/)?'
        r'([A-Za-z0-9_-]{11}|[A-Za-z0-9_-]+)'
    )

    @classmethod
    def is_instagram(cls, url: str) -> bool:
        """Check if URL is a valid Instagram post URL."""
        return any(pattern.match(url) for pattern in cls.INSTAGRAM_PATTERNS)

    @classmethod
    def is_youtube(cls, url: str) -> bool:
        """Check if URL is a valid YouTube URL."""
        return bool(cls.YOUTUBE_PATTERN.match(url))

    @classmethod
    def is_instagram_stories(cls, url: str) -> bool:
        """Check if URL is an Instagram Stories URL."""
        return '/stories/' in url

    @classmethod
    def is_youtube_playlist(cls, url: str) -> bool:
        """Check if URL is a YouTube playlist."""
        return '/playlist' in url or 'list=' in url

    @classmethod
    def extract_instagram_shortcode(cls, url: str) -> Optional[str]:
        """Extract shortcode from Instagram URL."""
        for pattern in cls.INSTAGRAM_PATTERNS:
            match = pattern.match(url)
            if match:
                groups = match.groups()
                return groups[-1]  # Last group is always the shortcode
        return None


# ============================================================================
# DOWNLOADERS
# ============================================================================

class MediaDownloader:
    """Base class for media downloaders."""

    def __init__(self, config: Config):
        self.config = config
        self.logger = logging.getLogger(self.__class__.__name__)

    def validate_file_size(self, file_path: str, max_size_mb: int) -> None:
        """Validate file size against limits."""
        size_mb = os.path.getsize(file_path) / (1024 * 1024)
        if size_mb > max_size_mb:
            raise FileSizeError(
                f"File size ({size_mb:.1f}MB) exceeds limit ({max_size_mb}MB)",
                f"Fayl hajmi ({size_mb:.1f}MB) Telegram cheklovidan oshib ketdi ({max_size_mb}MB)"
            )


class InstagramDownloader(MediaDownloader):
    """Instagram content downloader using Instaloader."""

    USER_AGENTS = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    ]

    def __init__(self, config: Config):
        super().__init__(config)
        self.loader = instaloader.Instaloader(
            download_comments=False,
            save_metadata=False,
            max_connection_attempts=config.INSTAGRAM_MAX_CONNECTION_ATTEMPTS,
            request_timeout=config.INSTAGRAM_REQUEST_TIMEOUT,
            user_agent=random.choice(self.USER_AGENTS)
        )
        self._http_client: Optional[httpx.Client] = None

    @property
    def http_client(self) -> httpx.Client:
        """Lazy initialization of HTTP client with connection pooling."""
        if self._http_client is None:
            self._http_client = httpx.Client(
                follow_redirects=True,
                timeout=self.config.REQUEST_TIMEOUT,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5)
            )
        return self._http_client

    def _resolve_share_reel(self, url: str) -> str:
        """Resolve share/reel URLs to actual reel URLs."""
        if '/share/reel/' not in url:
            return url

        try:
            response = self.http_client.get(
                url,
                headers={'User-Agent': random.choice(self.USER_AGENTS)}
            )
            if response.status_code != 200:
                raise DownloadError(
                    f"URL resolution failed: {response.status_code}",
                    "URL mavjud emas yoki maxfiy. Post umumiy ekanligini tekshiring."
                )
            return str(response.url)
        except httpx.RequestError as e:
            raise DownloadError(
                f"Network error: {e}",
                "Internet aloqasini tekshiring yoki VPN ishlatib ko'ring."
            )

    @retry_on_error()
    def download_post(self, url: str, temp_dir: str) -> List[str]:
        """Download Instagram post and return list of media files."""
        shortcode = URLValidator.extract_instagram_shortcode(url)
        if not shortcode:
            raise ValidationError("Invalid Instagram URL format")

        # Validate shortcode format
        if not re.match(r'^[A-Za-z0-9_-]+$', shortcode) or len(shortcode) < 10:
            raise ValidationError(
                "Invalid shortcode",
                "Noto'g'ri shortcode. Instagram URL'sini ilovadan nusxalang."
            )

        # Resolve share URLs
        final_url = self._resolve_share_reel(url)
        if final_url != url:
            new_shortcode = URLValidator.extract_instagram_shortcode(final_url)
            if new_shortcode:
                shortcode = new_shortcode

        # Update user agent for each request
        self.loader.context.user_agent = random.choice(self.USER_AGENTS)

        try:
            post = instaloader.Post.from_shortcode(self.loader.context, shortcode)
            self.loader.dirname_pattern = temp_dir
            self.loader.download_post(post, target=temp_dir)

            # Collect media files
            media_files = [
                os.path.join(temp_dir, f)
                for f in os.listdir(temp_dir)
                if f.endswith(('.jpg', '.jpeg', '.mp4', '.png'))
            ]

            if not media_files:
                raise DownloadError("No media files found")

            return sorted(media_files)

        except instaloader.exceptions.ProfileNotExistsException:
            raise DownloadError(
                "Profile not found",
                "Profil topilmadi. Username to'g'riligini tekshiring."
            )
        except instaloader.exceptions.PostChangedException:
            raise DownloadError(
                "Post changed or deleted",
                "Post o'zgartirilgan yoki o'chirilgan."
            )
        except instaloader.exceptions.InstaloaderException as e:
            error_msg = str(e).lower()
            if "not found" in error_msg or "invalid" in error_msg:
                raise DownloadError(
                    "Post not found",
                    "Post topilmadi. URL to'g'riligini tekshiring."
                )
            elif "rate limit" in error_msg:
                raise RateLimitError(
                    "Rate limited",
                    "Instagram API cheklovi. VPN yoqing yoki keyinroq urinib ko'ring."
                )
            elif "private" in error_msg:
                raise DownloadError(
                    "Private post",
                    "Post maxfiy. Faqat umumiy postlar yuklanadi."
                )
            raise DownloadError(f"Instagram error: {e}")

    @retry_on_error()
    def download_profile_content(
        self,
        username: str,
        options: List[str],
        temp_dir: str,
        max_posts: int = 5
    ) -> List[str]:
        """Download profile content based on options."""
        self.loader.context.user_agent = random.choice(self.USER_AGENTS)

        try:
            profile = instaloader.Profile.from_username(self.loader.context, username)
        except instaloader.exceptions.ProfileNotExistsException:
            raise DownloadError(
                "Profile not found",
                f"@{username} profili topilmadi."
            )

        posts: List[instaloader.Post] = []

        if '--reels' in options:
            posts.extend(
                p for p in profile.get_posts()
                if p.is_video and p.typename == 'Video'
            )
        if '--igtv' in options:
            posts.extend(profile.get_igtv_posts())
        if '--tagged' in options:
            posts.extend(profile.get_tagged_posts())

        if not posts:
            raise DownloadError(
                "No content found",
                f"@{username} profilida tanlangan turdagi kontent topilmadi."
            )

        posts = posts[:max_posts]
        media_files: List[str] = []

        for post in posts:
            try:
                self.loader.download_post(post, target=temp_dir)
                time.sleep(random.uniform(2, 5))  # Polite delay
            except Exception as e:
                self.logger.warning(f"Failed to download post {post.url}: {e}")
                continue

        media_files = [
            os.path.join(temp_dir, f)
            for f in os.listdir(temp_dir)
            if f.endswith(('.jpg', '.jpeg', '.mp4', '.png'))
        ]

        return sorted(media_files)


class YouTubeDownloader(MediaDownloader):
    """YouTube content downloader using yt-dlp."""

    def __init__(self, config: Config):
        super().__init__(config)
        self.base_opts = {
            'quiet': True,
            'no_warnings': True,
            'ffmpeg_location': config.FFMPEG_PATH,
            'outtmpl': '%(id)s.%(ext)s',
        }

    def _get_opts(
        self,
        temp_dir: str,
        as_audio: bool = False,
        playlist_limit: Optional[int] = None
    ) -> Dict[str, Any]:
        """Build yt-dlp options."""
        opts = self.base_opts.copy()
        opts['outtmpl'] = os.path.join(temp_dir, '%(id)s.%(ext)s')
        opts['paths'] = {'home': temp_dir}

        if as_audio:
            opts.update({
                'format': 'bestaudio/best',
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': self.config.YOUTUBE_AUDIO_QUALITY,
                }],
                'postprocessor_args': ['-ar', '44100', '-ac', '2'],
            })
        else:
            opts['format'] = self.config.YOUTUBE_VIDEO_FORMAT
            opts['merge_output_format'] = 'mp4'

        if playlist_limit:
            opts['playlistend'] = playlist_limit
        else:
            opts['noplaylist'] = True

        return opts

    @retry_on_error()
    def download(
        self,
        url: str,
        temp_dir: str,
        as_audio: bool = False,
        playlist_limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Download YouTube content and return file info list."""
        opts = self._get_opts(temp_dir, as_audio, playlist_limit)

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)

                entries = info.get('entries', [info])
                results = []

                for entry in entries:
                    if not entry:
                        continue

                    ext = 'mp3' if as_audio else 'mp4'
                    file_path = os.path.join(temp_dir, f"{entry['id']}.{ext}")

                    if os.path.exists(file_path):
                        max_size = (
                            self.config.MAX_AUDIO_SIZE_MB if as_audio 
                            else self.config.MAX_FILE_SIZE_MB
                        )
                        self.validate_file_size(file_path, max_size)

                        results.append({
                            'path': file_path,
                            'title': entry.get('title', 'Unknown'),
                            'id': entry['id'],
                            'duration': entry.get('duration'),
                        })

                if not results:
                    raise DownloadError("No files downloaded")

                return results

        except yt_dlp.DownloadError as e:
            error_msg = str(e).lower()
            if "copyright" in error_msg:
                raise DownloadError(
                    "Copyright restricted",
                    "Bu kontent mualliflik huquqi bilan himoyalangan."
                )
            elif "private" in error_msg:
                raise DownloadError(
                    "Private video",
                    "Video maxfiy. Faqat umumiy kontent yuklanadi."
                )
            elif "unavailable" in error_msg:
                raise DownloadError(
                    "Video unavailable",
                    "Video mavjud emas yoki o'chirilgan."
                )
            raise DownloadError(f"Download failed: {e}")


# ============================================================================
# FILE SENDER
# ============================================================================

class FileSender:
    """Handles sending files to Telegram with size validation."""

    def __init__(self, config: Config):
        self.config = config
        self.logger = logging.getLogger(self.__class__.__name__)

    def send_media(
        self,
        bot: telebot.TeleBot,
        chat_id: int,
        file_path: str,
        title: Optional[str] = None
    ) -> bool:
        """Send media file to Telegram chat."""
        file_path = Path(file_path)

        if not file_path.exists():
            self.logger.error(f"File not found: {file_path}")
            return False

        file_size_mb = file_path.stat().st_size / (1024 * 1024)
        ext = file_path.suffix.lower()

        try:
            with open(file_path, 'rb') as f:
                if ext in ('.jpg', '.jpeg', '.png'):
                    if file_size_mb > self.config.MAX_PHOTO_SIZE_MB:
                        self.logger.warning(f"Photo too large: {file_size_mb:.1f}MB")
                        bot.send_message(
                            chat_id,
                            f"⚠️ Rasm hajmi ({file_size_mb:.1f}MB) 50MB cheklovidan oshib ketdi."
                        )
                        return False
                    bot.send_photo(chat_id, f)

                elif ext == '.mp4':
                    if file_size_mb > self.config.MAX_FILE_SIZE_MB:
                        self.logger.warning(f"Video too large: {file_size_mb:.1f}MB")
                        bot.send_message(
                            chat_id,
                            f"⚠️ Video hajmi ({file_size_mb:.1f}MB) 2GB cheklovidan oshib ketdi."
                        )
                        return False
                    bot.send_video(chat_id, f, supports_streaming=True)

                elif ext == '.mp3':
                    if file_size_mb > self.config.MAX_AUDIO_SIZE_MB:
                        self.logger.warning(f"Audio too large: {file_size_mb:.1f}MB")
                        bot.send_message(
                            chat_id,
                            f"⚠️ Audio hajmi ({file_size_mb:.1f}MB) 50MB cheklovidan oshib ketdi."
                        )
                        return False
                    bot.send_audio(
                        chat_id, f,
                        title=title or 'Audio',
                        performer='YouTube'
                    )
                else:
                    self.logger.warning(f"Unsupported file type: {ext}")
                    return False

            return True

        except Exception as e:
            self.logger.error(f"Failed to send file: {e}")
            return False

    def send_media_batch(
        self,
        bot: telebot.TeleBot,
        chat_id: int,
        files: List[Union[str, Dict[str, Any]]]
    ) -> int:
        """Send multiple media files. Returns count of successful sends."""
        sent_count = 0

        for item in files:
            if isinstance(item, dict):
                file_path = item['path']
                title = item.get('title')
            else:
                file_path = item
                title = None

            if self.send_media(bot, chat_id, file_path, title):
                sent_count += 1
            time.sleep(0.5)  # Avoid flooding

        return sent_count


# ============================================================================
# USER SESSION MANAGEMENT
# ============================================================================

@dataclass
class UserSession:
    """User session state."""
    chat_id: int
    awaiting_playlist_limit: bool = False
    pending_url: Optional[str] = None
    last_activity: float = field(default_factory=time.time)

    def touch(self) -> None:
        """Update last activity timestamp."""
        self.last_activity = time.time()

    def is_expired(self, timeout: float = 300) -> bool:
        """Check if session has expired."""
        return time.time() - self.last_activity > timeout


class SessionManager:
    """Manages user sessions with automatic cleanup."""

    def __init__(self, expiry_seconds: float = 300):
        self.sessions: Dict[int, UserSession] = {}
        self.expiry_seconds = expiry_seconds
        self.logger = logging.getLogger(self.__class__.__name__)

    def get(self, chat_id: int) -> UserSession:
        """Get or create user session."""
        if chat_id not in self.sessions:
            self.sessions[chat_id] = UserSession(chat_id=chat_id)
        return self.sessions[chat_id]

    def set_awaiting_playlist(self, chat_id: int, url: str) -> None:
        """Set session to await playlist limit input."""
        session = self.get(chat_id)
        session.awaiting_playlist_limit = True
        session.pending_url = url
        session.touch()

    def clear_awaiting(self, chat_id: int) -> Optional[str]:
        """Clear awaiting state and return pending URL."""
        session = self.get(chat_id)
        url = session.pending_url
        session.awaiting_playlist_limit = False
        session.pending_url = None
        session.touch()
        return url

    def cleanup_expired(self) -> None:
        """Remove expired sessions."""
        expired = [
            cid for cid, session in self.sessions.items()
            if session.is_expired(self.expiry_seconds)
        ]
        for cid in expired:
            del self.sessions[cid]
        if expired:
            self.logger.debug(f"Cleaned up {len(expired)} expired sessions")


# ============================================================================
# BOT APPLICATION
# ============================================================================

class BotApp:
    """Main bot application class."""

    def __init__(self):
        self.config = Config()
        self.config.validate()

        self.logger = setup_logging(self.config.LOG_LEVEL)
        self.logger.info("Initializing bot...")

        self.bot = telebot.TeleBot(self.config.TOKEN, parse_mode='HTML')
        self.sessions = SessionManager()

        self.ig_downloader = InstagramDownloader(self.config)
        self.yt_downloader = YouTubeDownloader(self.config)
        self.file_sender = FileSender(self.config)

        self._register_handlers()
        self.logger.info("Bot initialized successfully")

    def _register_handlers(self) -> None:
        """Register all message handlers."""

        @self.bot.message_handler(commands=['start'])
        @rate_limit(self.config.RATE_LIMIT_SECONDS)
        @handle_errors
        def start(message):
            self.bot.reply_to(
                message,
                "<b>Salom! 👋</b>\n\n"
                "Men Instagram va YouTube'dan kontent yuklay olaman:\n"
                "📸 <b>Instagram:</b> Postlar, Reels, IGTV, karusel\n"
                "🎥 <b>YouTube:</b> Videolar, Shorts, pleylistlar\n\n"
                "ℹ️ Yordam uchun /help buyrug'ini ishlating."
            )

        @self.bot.message_handler(commands=['help'])
        @rate_limit(self.config.RATE_LIMIT_SECONDS)
        @handle_errors
        def help_command(message):
            self.bot.reply_to(
                message,
                "<b>📋 Botdan foydalanish bo'yicha yo'riqnoma:</b>\n\n"
                "<b>Instagram:</b>\n"
                "• Post URL'sini yuboring ( /p/, /reel/, /tv/ )\n"
                "• Karusel postlar ham qo'llab-quvvatlanadi\n\n"
                "<b>YouTube:</b>\n"
                "• Video yoki Shorts URL'sini yuboring\n"
                "• Pleylist uchun limit so'raladi (1-20)\n\n"
                "<b>Profil yuklash:</b>\n"
                "• /profile username [--reels|--igtv|--tagged]"
            )

        @self.bot.message_handler(commands=['profile'])
        @rate_limit(self.config.RATE_LIMIT_SECONDS)
        @handle_errors
        def profile_command(message):
            args = message.text.split()
            if len(args) < 2:
                raise ValidationError(
                    "Usage: /profile username [--reels|--igtv|--tagged]"
                )

            username = args[1].lstrip('@')
            options = [opt for opt in args[2:] if opt in ['--reels', '--igtv', '--tagged']]
            if not options:
                options = ['--reels', '--igtv', '--tagged']

            if any(opt in args for opt in ['--stories', '--highlights']):
                self.bot.reply_to(
                    message,
                    "⚠️ Stories va Highlights login talab qiladi, qo'llab-quvvatlanmaydi."
                )
                return

            self.bot.reply_to(
                message,
                f"📸 @{username} profilidan {', '.join(options)} yuklayapman..."
            )

            with tempfile.TemporaryDirectory() as temp_dir:
                files = self.ig_downloader.download_profile_content(
                    username, options, temp_dir
                )

                if not files:
                    self.bot.send_message(
                        message.chat.id,
                        f"❌ @{username} profilida umumiy kontent topilmadi."
                    )
                    return

                self.bot.send_message(
                    message.chat.id,
                    f"📤 {len(files)} ta fayl yuboryapman..."
                )

                sent = self.file_sender.send_media_batch(
                    self.bot, message.chat.id, files
                )

                self.bot.send_message(
                    message.chat.id,
                    f"✅ {sent}/{len(files)} ta fayl yuborildi!"
                )

        @self.bot.message_handler(func=lambda msg: msg.text.strip().isdigit())
        @rate_limit(self.config.RATE_LIMIT_SECONDS)
        @handle_errors
        def handle_playlist_limit(message):
            chat_id = message.chat.id
            session = self.sessions.get(chat_id)

            if not session.awaiting_playlist_limit:
                return

            url = self.sessions.clear_awaiting(chat_id)
            if not url:
                return

            try:
                limit = int(message.text.strip())
                if not 1 <= limit <= self.config.MAX_PLAYLIST_ITEMS:
                    raise ValidationError(
                        f"1 dan {self.config.MAX_PLAYLIST_ITEMS} gacha raqam kiriting"
                    )
            except ValueError:
                raise ValidationError("Faqat raqam kiriting")

            self.bot.reply_to(
                message,
                f"🎶 Pleylistdan {limit} ta video yuklayapman..."
            )

            self._download_youtube(url, chat_id, playlist_limit=limit)

        @self.bot.message_handler(func=lambda msg: True)
        @rate_limit(self.config.RATE_LIMIT_SECONDS)
        @handle_errors
        def handle_message(message):
            chat_id = message.chat.id
            text = message.text.strip()

            # Check if awaiting playlist limit
            session = self.sessions.get(chat_id)
            if session.awaiting_playlist_limit:
                return  # Let the digit handler handle it

            if URLValidator.is_instagram_stories(text):
                self.bot.reply_to(
                    message,
                    "⚠️ Instagram Stories qo'llab-quvvatlanmaydi (login talab qiladi)."
                )
                return

            if URLValidator.is_instagram(text):
                self.bot.reply_to(message, "📸 Instagram kontentini yuklayapman...")
                self._download_instagram(text, chat_id)

            elif URLValidator.is_youtube(text):
                if URLValidator.is_youtube_playlist(text):
                    self.bot.reply_to(
                        message,
                        f"🎶 Pleylist aniqlandi. Nechta video yuklashni xohlaysiz? (1-{self.config.MAX_PLAYLIST_ITEMS})"
                    )
                    self.sessions.set_awaiting_playlist(chat_id, text)
                else:
                    keyboard = InlineKeyboardMarkup(row_width=2)
                    keyboard.add(
                        InlineKeyboardButton("🎵 Audio (.mp3)", callback_data=f"audio|{text}"),
                        InlineKeyboardButton("🎬 Video (.mp4)", callback_data=f"video|{text}")
                    )
                    self.bot.send_message(
                        chat_id,
                        "🎥 YouTube kontentini qanday yuklashni xohlaysiz?",
                        reply_markup=keyboard
                    )
            else:
                self.bot.reply_to(
                    message,
                    "⚠️ Iltimos, to'g'ri Instagram yoki YouTube URL'sini yuboring.\n"
                    "ℹ️ Yordam uchun /help buyrug'ini ishlating."
                )

        @self.bot.callback_query_handler(func=lambda call: True)
        @handle_errors
        def handle_callback(call):
            chat_id = call.message.chat.id
            data = call.data.split('|', 1)

            if len(data) != 2:
                self.bot.answer_callback_query(call.id, "Noto'g'ri ma'lumot")
                return

            action, url = data

            if action == 'audio':
                if not os.path.exists(self.config.FFMPEG_PATH):
                    self.bot.answer_callback_query(
                        call.id, "❌ ffmpeg o'rnatilmagan!", show_alert=True
                    )
                    return

                self.bot.answer_callback_query(call.id, "🎵 Audio yuklanmoqda...")
                self.bot.send_message(chat_id, "🎵 Audio (.mp3) yuklayapman...")
                self._download_youtube(url, chat_id, as_audio=True)

            elif action == 'video':
                self.bot.answer_callback_query(call.id, "🎬 Video yuklanmoqda...")
                self.bot.send_message(chat_id, "🎬 Video (.mp4) yuklayapman...")
                self._download_youtube(url, chat_id, as_audio=False)

    def _download_instagram(self, url: str, chat_id: int) -> None:
        """Download and send Instagram content."""
        start_time = time.time()

        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                files = self.ig_downloader.download_post(url, temp_dir)

                self.bot.send_message(chat_id, f"📤 {len(files)} ta fayl yuboryapman...")

                sent = self.file_sender.send_media_batch(self.bot, chat_id, files)

                elapsed = time.time() - start_time
                self.bot.send_message(
                    chat_id,
                    f"✅ Yuklash yakunlandi! ({elapsed:.1f}s) {sent}/{len(files)} ta fayl"
                )

            except Exception as e:
                self.logger.exception(f"Instagram download failed: {e}")
                raise

    def _download_youtube(
        self,
        url: str,
        chat_id: int,
        as_audio: bool = False,
        playlist_limit: Optional[int] = None
    ) -> None:
        """Download and send YouTube content."""
        start_time = time.time()

        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                files = self.yt_downloader.download(
                    url, temp_dir, as_audio, playlist_limit
                )

                self.bot.send_message(
                    chat_id,
                    f"📤 {len(files)} ta {'audio' if as_audio else 'video'} yuboryapman..."
                )

                sent = self.file_sender.send_media_batch(self.bot, chat_id, files)

                elapsed = time.time() - start_time
                self.bot.send_message(
                    chat_id,
                    f"✅ Yuklash yakunlandi! ({elapsed:.1f}s) {sent}/{len(files)} ta fayl"
                )

            except Exception as e:
                self.logger.exception(f"YouTube download failed: {e}")
                raise

    def run(self) -> None:
        """Start the bot."""
        self.logger.info("Bot is running...")
        try:
            self.bot.infinity_polling(
                timeout=60,
                long_polling_timeout=30
            )
        except Exception as e:
            self.logger.critical(f"Bot crashed: {e}")
            raise


# ============================================================================
# ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    app = BotApp()
    app.run()
