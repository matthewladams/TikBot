from calculator import calculateBitrate, calculateBitrateAudioOnly
import functools
import discord
import os
import ffmpeg
import traceback
import asyncio
import logging
from dotenv import load_dotenv 
from downloader import download, download_with_retries
from compressionMessages import getCompressionMessage, messages as COMPRESSION_MESSAGE_EXAMPLES
from validator import extractUrl, isSupportedUrl
from dbInteraction import (
    clearDmMessages,
    doesPostExist,
    getRecentDmMessages,
    getUserPostStats,
    saveDmMessage,
    savePost,
)
from llm_chat import (
    LLMChatError,
    contains_bot_mention,
    generate_compression_message,
    generate_dm_reply,
    is_chat_allowed,
    is_llm_compression_messages_enabled,
    split_discord_message,
    strip_bot_mention,
)
from concurrent.futures import ThreadPoolExecutor
from version import get_status_text, get_version_label

SKIP_STRINGS = ['🙅‍♂️', '🙅‍♀️', '❌']
REPOST_BYPASS_STRINGS = ['👾']

load_dotenv()

intents = discord.Intents.default()
intents.message_content = True

client = discord.Client(intents=intents)
logger = logging.getLogger(__name__)


def get_worker_thread_count():
    try:
        return max(1, int(os.getenv('TIKBOT_WORKER_THREADS', '2')))
    except ValueError:
        return 2


blocking_executor = ThreadPoolExecutor(
    max_workers=get_worker_thread_count(),
    thread_name_prefix='tikbot-blocking',
)

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=os.getenv("TIKBOT_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

def get_file_size_limit():
    try:
        size_mb = float(os.getenv('TIKBOT_FILE_SIZE_LIMIT', '8'))
        return size_mb * 1_000_000
    except ValueError:
        return 8_000_000

def get_transcode_scale_filter(video_bitrate_kbps):
    # Avoid upscaling, and drop long low-bitrate videos to 480p for better visual quality.
    max_height = 480 if video_bitrate_kbps <= 320 else 720
    return f"scale=-2:min({max_height}\\,ih)"


async def run_blocking(func, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        blocking_executor,
        functools.partial(func, *args, **kwargs),
    )


def get_compressed_filename(fileName):
    return os.path.join(
        os.path.dirname(fileName),
        f"small_{os.path.basename(os.path.splitext(fileName)[0])}.mp4"
    )


def get_cleanup_file_candidates(fileName):
    return list(dict.fromkeys([fileName, get_compressed_filename(fileName)]))


def _transcode_audio(fileName, audioFilename, audio_bitrate):
    ffmpeg.input(fileName).output(audioFilename, **{
        'b:a': f"{audio_bitrate}k",
        'threads': '1'
    }).run()


def _transcode_video(fileName, compressed_filename, output_kwargs):
    ffmpeg.input(fileName).output(
        compressed_filename,
        **output_kwargs
    ).run(overwrite_output=True)


def _log_background_send_result(future):
    try:
        future.result()
    except Exception as e:
        logger.warning("Failed to send background Discord message: %s", e)


async def update_presence():
    activity = discord.Game(name=get_status_text())
    await client.change_presence(activity=activity)
    logger.info("Presence updated to %s", activity.name)

async def send_error_message(channel, error_message, exception=None):
    """Sends a user-friendly error message to the Discord channel"""
    base_message = f"😅 Oops! {error_message}"
    if exception:
        error_details = str(exception).split('\n')[0]  # Get first line of error
        base_message += f"\nError details: {error_details}"
    try:
        await channel.send(base_message)
    except Exception as e:
        logger.warning("Failed to send error message: %s", e)

async def handle_audio_conversion(message, url):
    """Handles audio conversion requests in DMs"""
    try:
        await message.author.send('Attempting to turn this into a MP3 for ya.')
        
        downloadResponse = await run_blocking(download, url)
        fileName = downloadResponse['fileName']
        duration = downloadResponse['duration']
        messages = downloadResponse['messages']

        logger.info("Downloaded: %s For User: %s", fileName, message.author)

        if messages.startswith("Error"):
            await send_error_message(message.author, "Failed to download the audio.", messages)
            return

        audioFilename = f"audio_{fileName}.mp3"
        calcResult = calculateBitrateAudioOnly(duration)
        
        try:
            await run_blocking(_transcode_audio, fileName, audioFilename, calcResult.audioBitrate)
            
            with open(audioFilename, 'rb') as fp:
                await message.author.send(file=discord.File(fp, str(audioFilename)))
        except Exception as e:
            await send_error_message(
                message.author,
                "Failed to convert or send the audio file.",
                e
            )
        finally:
            # Clean up files if they exist
            for file in [fileName, audioFilename]:
                if os.path.exists(file):
                    os.remove(file)
                    
    except Exception as e:
        await send_error_message(
            message.author,
            "Something unexpected happened while processing your audio request.",
            e
        )

async def process_video(message, fileName, duration, file_size_limit, downloadResponse):
    """Processes and sends video files"""
    try:
        fileSize = await run_blocking(lambda: os.stat(fileName).st_size)
        
        # Check for unsupported codec
        probe = await run_blocking(ffmpeg.probe, fileName)
        video_streams = [stream for stream in probe["streams"] if stream["codec_type"] == "video"]

        if not video_streams:
            await send_error_message(
                message.channel,
                "Downloaded media did not contain a video stream."
            )
            return
        
        isUnsupportedCodec = not any(track["codec_name"] in ["h264", "hevc"] for track in video_streams)

        if isUnsupportedCodec:
            await message.channel.send(
                "Video will not play inline without re-encoding, so I'm gonna do that for you :)", 
                delete_after=180
            )
        
        if fileSize < file_size_limit and not isUnsupportedCodec:
            await send_original_video(message, fileName, downloadResponse)
        else:
            await send_compressed_video(
                message,
                fileName,
                duration,
                file_size_limit,
                downloadResponse,
                isUnsupportedCodec,
                file_size=fileSize,
            )
            
    except Exception as e:
        await send_error_message(
            message.channel,
            "Failed to process the video file.",
            e
        )
        raise  # Re-raise to handle cleanup in the caller

async def send_original_video(message, fileName, downloadResponse):
    """Sends the original video file"""
    try:
        with open(fileName, 'rb') as fp:
            await message.channel.send(file=discord.File(fp, str(fileName)))
            try:
                await run_blocking(
                    savePost,
                    message.author.name,
                    downloadResponse['videoId'],
                    downloadResponse.get('platform', 'unknown'),
                    message.id,
                )
            except Exception as e:
                logger.warning("Failed to save post details: %s", e)
    except Exception as e:
        await send_error_message(
            message.channel,
            "Failed to send the original video.",
            e
        )
        raise

async def _send_llm_compression_notice(
    message,
    *,
    file_size,
    file_size_limit,
    duration,
    downloadResponse,
):
    user_stats = None
    author_username = getattr(message.author, 'name', None)
    if author_username:
        try:
            user_stats = await run_blocking(getUserPostStats, author_username)
        except Exception as e:
            logger.warning("Failed to load post stats for %s: %s", author_username, e)

    author_display = (
        getattr(message.author, 'display_name', None)
        or author_username
    )
    try:
        notice_text = await generate_compression_message(
            file_size_bytes=file_size,
            file_size_limit=file_size_limit,
            duration_seconds=duration,
            platform=downloadResponse.get('platform') if isinstance(downloadResponse, dict) else None,
            author_name=author_display,
            user_stats=user_stats,
            sample_messages=COMPRESSION_MESSAGE_EXAMPLES,
        )
    except Exception as e:
        logger.warning("Falling back to static compression message: %s", e)
        notice_text = getCompressionMessage()

    await message.channel.send(
        notice_text,
        delete_after=180,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def send_compressed_video(
    message,
    fileName,
    duration,
    file_size_limit,
    downloadResponse,
    isUnsupportedCodec,
    file_size=None,
):
    """Compresses and sends the video file"""
    notice_task = None
    try:
        logger.info("Duration = %s", duration)
        if not duration:
            try:
                probe = await run_blocking(ffmpeg.probe, fileName)
                format_duration = float(probe.get('format', {}).get('duration') or 0)
                stream_duration = 0.0
                for stream in probe.get('streams', []):
                    if stream.get('codec_type') == 'video' and stream.get('duration'):
                        stream_duration = float(stream['duration'])
                        break
                duration = format_duration or stream_duration or 0
                logger.info("Resolved duration via ffprobe: %s", duration)
            except Exception as e:
                logger.warning("Failed to probe duration for %s: %s", fileName, e)
        if file_size is None:
            try:
                file_size = await run_blocking(lambda: os.stat(fileName).st_size)
            except Exception:
                file_size = None

        if not isUnsupportedCodec:
            if is_llm_compression_messages_enabled():
                notice_task = asyncio.create_task(
                    _send_llm_compression_notice(
                        message,
                        file_size=file_size,
                        file_size_limit=file_size_limit,
                        duration=duration,
                        downloadResponse=downloadResponse,
                    )
                )
            else:
                await message.channel.send(getCompressionMessage(), delete_after=180)

        calcResult = calculateBitrate(duration)
        compressed_filename = get_compressed_filename(fileName)

        try:
            # Target HEVC-in-MP4 for better compression while keeping Discord-friendly playback flags.
            output_kwargs = {
                'c:v': 'libx265',
                'b:v': f"{calcResult.videoBitrate}k",
                'maxrate': f"{calcResult.videoBitrate}k",
                'c:a': 'aac',
                'b:a': f"{calcResult.audioBitrate}k",
                'bufsize': f"{2 * calcResult.videoBitrate}k",
                'vf': get_transcode_scale_filter(calcResult.videoBitrate),
                'pix_fmt': 'yuv420p',
                'profile:v': 'main',
                'tag:v': 'hvc1',
                'preset': 'medium',
                'fs': int(file_size_limit),
                'movflags': '+faststart',
                'f': 'mp4',
            }
            if calcResult.maxDuration:
                output_kwargs['t'] = calcResult.maxDuration

            try:
                await run_blocking(_transcode_video, fileName, compressed_filename, output_kwargs)
            finally:
                if notice_task is not None and not notice_task.done():
                    notice_task.cancel()
                    try:
                        await notice_task
                    except asyncio.CancelledError:
                        pass
                elif notice_task is not None:
                    try:
                        await notice_task
                    except Exception as e:
                        logger.warning("Background compression notice failed: %s", e)
            
            # Check file size after compression
            compressed_file_size = await run_blocking(lambda: os.stat(compressed_filename).st_size)
            if compressed_file_size > file_size_limit:
                await message.channel.send(
                    f"⚠️ Error: Compressed file size is {compressed_file_size / 1_000_000:.2f}MB, exceeding the 8MB limit."
                )
                return
            
            original_probe, compressed_probe = await asyncio.gather(
                run_blocking(ffmpeg.probe, fileName),
                run_blocking(ffmpeg.probe, compressed_filename),
            )

            original_duration = float(original_probe.get('format', {}).get('duration') or 0)
            if not original_duration:
                original_duration = float(original_probe.get('streams', [{}])[0].get('duration', 0) or 0)

            compressed_duration = float(compressed_probe.get('format', {}).get('duration') or 0)
            if not compressed_duration:
                compressed_duration = float(compressed_probe.get('streams', [{}])[0].get('duration', 0) or 0)
            
            if compressed_duration < original_duration and compressed_duration > 1:
                # Check if the difference is greater than 1 second or 5% of the original duration
                if (original_duration - compressed_duration) > max(1, 0.05 * original_duration):
                    await message.channel.send(
                        f"⚠️ Warning: Video was truncated from {original_duration:.1f}s to {compressed_duration:.1f}s to maintain quality within file size limits."
                    )
            elif(calcResult.durationLimited):
                await message.channel.send(
                    f"⚠️ Warning: Video was truncated to maintain quality within file size limits."
                )
            
            with open(compressed_filename, 'rb') as fp:
                await message.channel.send(file=discord.File(fp, str(compressed_filename)))
                
                if calcResult.durationLimited:
                    await message.channel.send('Video duration was limited to keep quality above total potato.')
                
                try:
                    await run_blocking(
                        savePost,
                        message.author.name,
                        downloadResponse['videoId'],
                        downloadResponse.get('platform', 'unknown'),
                        message.id,
                    )
                except Exception as e:
                    logger.warning("Failed to save post details: %s", e)
                    
        except Exception as e:
            await send_error_message(
                message.channel,
                "Failed to compress or send the video. It might be too long or complex.",
                e
            )
            raise
            
    except Exception as e:
        await send_error_message(
            message.channel,
            "Failed to process the compressed video.",
            e
        )
        raise

def _is_bot_mentioned(message):
    bot_user = client.user
    if bot_user is None:
        return False
    mentions = getattr(message, 'mentions', None) or []
    return any(getattr(user, 'id', None) == getattr(bot_user, 'id', None) for user in mentions)


async def _resolve_referenced_message(message):
    reference = getattr(message, 'reference', None)
    if reference is None:
        return None
    resolved = getattr(reference, 'resolved', None)
    if resolved is not None and hasattr(resolved, 'attachments'):
        return resolved
    ref_id = getattr(reference, 'message_id', None)
    if ref_id is None or not hasattr(message.channel, 'fetch_message'):
        return None
    try:
        return await message.channel.fetch_message(ref_id)
    except Exception as e:
        logger.warning("Failed to fetch referenced message %s: %s", ref_id, e)
        return None


async def _should_reply_to_channel_mention(message):
    if not _is_bot_mentioned(message):
        return False
    bot_user_id = getattr(client.user, 'id', None)
    if contains_bot_mention(getattr(message, 'content', ''), bot_user_id):
        return True
    reference = getattr(message, 'reference', None)
    if reference is None:
        return True
    ref_message = await _resolve_referenced_message(message)
    if ref_message is None:
        return False
    if getattr(ref_message, 'attachments', None) or getattr(ref_message, 'embeds', None):
        return False
    if not (getattr(ref_message, 'content', None) or '').strip():
        return False
    return True


async def handle_llm_chat(message, *, prompt_text=None, is_dm=True):
    """Handles LLM chat requests in DMs and server @mentions."""
    if is_dm:
        conversation_key = str(message.author.id)
        author_label = None
        content = message.content if prompt_text is None else prompt_text
    else:
        channel_id = getattr(message.channel, 'id', None)
        conversation_key = f"channel:{channel_id}" if channel_id is not None else f"user:{message.author.id}"
        author_label = getattr(message.author, 'display_name', None) or getattr(message.author, 'name', None)
        content = (
            strip_bot_mention(message.content, getattr(client.user, 'id', None))
            if prompt_text is None
            else prompt_text
        )

    async def load_history(conv_key, limit):
        try:
            return await run_blocking(getRecentDmMessages, conv_key, limit)
        except Exception as e:
            logger.warning("Failed to load chat history for %s: %s", conv_key, e)
            return []

    async def save_message(conv_key, role, msg_content):
        try:
            await run_blocking(saveDmMessage, conv_key, role, msg_content)
        except Exception as e:
            logger.warning("Failed to save chat message for %s: %s", conv_key, e)

    async def clear_history(conv_key):
        try:
            await run_blocking(clearDmMessages, conv_key)
        except Exception as e:
            logger.warning("Failed to clear chat history for %s: %s", conv_key, e)
            raise LLMChatError(
                "Failed to clear your conversation history in the database."
            ) from e

    try:
        typing_cm = message.channel.typing() if hasattr(message.channel, 'typing') else None
        if typing_cm is not None:
            async with typing_cm:
                reply = await generate_dm_reply(
                    conversation_key,
                    content,
                    load_history=load_history,
                    save_message=save_message,
                    clear_history=clear_history,
                    author_label=author_label,
                )
        else:
            reply = await generate_dm_reply(
                conversation_key,
                content,
                load_history=load_history,
                save_message=save_message,
                clear_history=clear_history,
                author_label=author_label,
            )

        no_mentions = discord.AllowedMentions.none()
        for idx, chunk in enumerate(split_discord_message(reply)):
            send_kwargs = {"allowed_mentions": no_mentions}
            if not is_dm and idx == 0:
                send_kwargs["reference"] = message
                send_kwargs["mention_author"] = False
            await message.channel.send(chunk, **send_kwargs)
    except LLMChatError as e:
        await send_error_message(message.channel, str(e))
    except Exception as e:
        await send_error_message(
            message.channel,
            "Something unexpected happened while generating a reply.",
            e,
        )


async def handle_dm_chat(message):
    await handle_llm_chat(message, is_dm=True)


async def handleMessage(message):
    """Main message handler with comprehensive error handling"""
    try:
        if message.author == client.user or getattr(message.author, 'bot', False):
            return

        # Handle DM messages
        if isinstance(message.channel, discord.DMChannel):
            if message.content.startswith('🎵'):
                url = message.content.replace('🎵', '')
                await handle_audio_conversion(message, url)
            elif is_chat_allowed(getattr(message.author, 'id', None)):
                await handle_llm_chat(message, is_dm=True)
            else:
                await message.author.send('👋')
            return

        # Handle @TikBot mentions in any server channel (ignoring reply-pings to media posts)
        if is_chat_allowed(getattr(message.author, 'id', None)) and await _should_reply_to_channel_mention(message):
            await handle_llm_chat(message, is_dm=False)
            return

        # Only process messages in TikTok channels
        if not message.channel.name.startswith("tik-tok"):
            return

        # Handle hello command
        if message.content.startswith('$hello'):
            await message.channel.send('Hello!')
            return

        # Extract and validate URL
        try:
            extractResponse = extractUrl(message.content)
            url = extractResponse["url"]
            messages = extractResponse['messages']
            
            if messages.startswith("Error"):
                await send_error_message(
                    message.channel,
                    "Failed to extract a valid URL from your message.",
                    messages
                )
                return
        except Exception as e:
            await send_error_message(
                message.channel,
                "Failed to process the URL from your message.",
                e
            )
            return

        logger.info("Got URL: %s For User: %s", url, message.author)

        # Skip download if any skip strings are present
        if any(skip_str in message.content for skip_str in SKIP_STRINGS):
            return

        silentMode = False

        # Validate URL unless bypassed
        if '🤖' not in message.content:
            try:
                validateResponse = isSupportedUrl(url)
                messages = validateResponse['messages']
                silentMode = validateResponse['silentMode']
                
                if messages.startswith("Error"):
                    await send_error_message(
                        message.channel,
                        "Failed to validate the URL.",
                        messages
                    )
                    return
                    
                if validateResponse['supported'] == 'false':
                    return
            except Exception as e:
                await send_error_message(
                    message.channel,
                    "Failed to validate the URL.",
                    e
                )
                return

        if not silentMode:
            await message.channel.send('TikBot downloading video now!', delete_after=10)
            if messages.startswith("Reddit"):
                await message.channel.send(messages)

        detectRepost = not any(bypass_str in message.content for bypass_str in REPOST_BYPASS_STRINGS)

        # Download with retries
        downloadResponse = {'fileName': '', 'duration': 0, 'messages': '', 'videoId': '', 'repost': False, 'repostOriginalMesssageId': ''}
        message_loop = asyncio.get_running_loop()

        def notify_retry(_attempt, _response):
            if not silentMode:
                retry_notice = asyncio.run_coroutine_threadsafe(
                    message.channel.send('Download failed. Retrying!', delete_after=10),
                    message_loop,
                )
                retry_notice.add_done_callback(_log_background_send_result)

        try:
            downloadResponse = await run_blocking(
                download_with_retries,
                url,
                retries=4,
                on_retry=notify_retry,
                detect_repost=detectRepost,
            )
        except Exception as e:
            await send_error_message(
                message.channel,
                "Failed to download after multiple attempts.",
                e
            )
            return

        fileName = downloadResponse['fileName']
        duration = downloadResponse['duration']
        messages = downloadResponse['messages']
        repost = downloadResponse['repost']
        repostOriginalMesssageId = downloadResponse['repostOriginalMesssageId']

        logger.info("Downloaded: %s For User: %s", fileName, message.author)

        if messages.startswith("Error"):
            if not silentMode:
                await send_error_message(
                    message.channel,
                    "Failed to download the content.",
                    messages
                )
            return

        # Handle reposts
        if repost:
            try:
                if os.path.exists(fileName):
                    await run_blocking(os.remove, fileName)
                    
                originalPost = await message.channel.fetch_message(repostOriginalMesssageId)
                await message.channel.send(messages, reference=originalPost)
            except Exception as e:
                await message.channel.send(f'{messages} (Failed to find original post to reply to)')
            return

        # Post a temporary download method note for TikTok.
        if (
            not silentMode
            and downloadResponse.get('platform') == 'tiktok'
            and messages
            and not messages.startswith("Error")
        ):
            await message.channel.send(messages, delete_after=10)

        # Process the video
        try:
            await process_video(message, fileName, duration, get_file_size_limit(), downloadResponse)
        finally:
            # Clean up files
            for file in get_cleanup_file_candidates(fileName):
                if os.path.exists(file):
                    await run_blocking(os.remove, file)

    except Exception as e:
        error_traceback = traceback.format_exc()
        logger.error("Unexpected error in handleMessage: %s", error_traceback)
        await send_error_message(
            message.channel or message.author,
            "Something unexpected happened while processing your request.",
            e
        )

@client.event
async def on_ready():
    logger.info('We have logged in as %s (%s)', client.user, get_version_label())
    try:
        await update_presence()
    except Exception as e:
        logger.warning("Failed to update Discord presence: %s", e)

@client.event
async def on_message(message):
    await handleMessage(message)

if __name__ == "__main__":
    client.run(os.getenv('TOKEN'))
