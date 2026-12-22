import logging
import os
import re
import shutil
import time
from datetime import datetime
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import ffmpeg
import requests
import yt_dlp
from yt_dlp.networking.impersonate import ImpersonateTarget
from yt_dlp.utils import DownloadError

from dbInteraction import doesPostExist
from validator import normalize_platform
from tiktok_embed_fallback import download_tiktok_embed_video_playwright, get_tiktok_embed_url

logger = logging.getLogger(__name__)

_KKCLIP_REEL_RE = re.compile(r"/(?:reel|p|tv)/(?P<shortcode>[^/?#]+)", re.IGNORECASE)
_VREDDIT_ID_RE = re.compile(r"^https://v\.redd\.it/(?P<id>[A-Za-z0-9]+)/")
# Videos embedded in comments: vxreddit only echoes this player link as text, with no og:video.
_REDDIT_INLINE_VIDEO_RE = re.compile(r"reddit\.com/link/[A-Za-z0-9]+/video/(?P<id>[A-Za-z0-9]+)/player")
_META_MEDIA_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:video(?::secure_url)?|twitter:player:stream)["\'][^>]+content=["\'](?P<url>[^"\']+)["\']',
    re.IGNORECASE,
)
# web_embedded mostly exposes muxed HLS streams (no exact filesize) plus 360p format 18,
# so start with a <=720p H.264 selector (landscape or portrait) that avoids 403-prone format 18 first.
_YOUTUBE_WEB_EMBEDDED_FORMATS = [
    'b[vcodec^=avc1][height<=1280][width<=1280][format_id!=18]/bv*[vcodec^=avc1][height<=1280][width<=1280]+ba[ext=m4a]/b[height<=1280][width<=1280]',
    'bv*+ba/b',
    'best',
]

class _YtdlpLogger:
    def __init__(self, base_logger: logging.Logger):
        self._logger = base_logger

    def debug(self, msg):
        self._logger.debug("yt-dlp: %s", msg)

    def info(self, msg):
        self._logger.info("yt-dlp: %s", msg)

    def warning(self, msg):
        self._logger.warning("yt-dlp: %s", msg)

    def error(self, msg):
        # Avoid double-reporting errors; DownloadError already surfaces them.
        self._logger.debug("yt-dlp error: %s", msg)


_YTDLP_LOGGER = _YtdlpLogger(logger)


def _get_format_candidates(video_url: str) -> list[str]:
    """Return an ordered list of format strings to try for the given URL."""
    lowered_url = video_url.lower()
    candidates: list[str] = []

    if 'youtube.com' in lowered_url or 'youtu.be' in lowered_url:
        # Prefer a higher-quality MP4/M4A pair that still fits under Discord's upload budget.
        candidates.append('bestvideo[ext=mp4][filesize<7M]+bestaudio[ext=m4a][filesize<1050K]/b[ext=mp4][filesize<8M]/best[filesize<8M]')
        # Longer videos have nothing under budget (and DASH sizes are often unknown), so fall back to a
        # modest H.264 stream (<=720p landscape or portrait) and let compression shrink it. Format 18 ('best') regularly 403s.
        candidates.append('bv*[vcodec^=avc1][height<=1280][width<=1280]+ba[ext=m4a]/bv*[height<=1280][width<=1280]+ba/b[height<=1280][width<=1280]')
        candidates.append('bv*+ba/b')
    elif 'tiktok.com' in lowered_url:
        candidates.append('best[filesize<8M][vcodec!=none]/worst[vcodec!=none]')
    elif 'twitch.tv' in lowered_url:
        candidates.append('best[filesize<8M][format_id!*=portrait]/worst[format_id!*=portrait]')
    else:
        candidates.append('best[filesize<8M][vcodec!=none]/worst[vcodec!=none]')

    if 'reddit.com' in lowered_url or 'redd.it' in lowered_url:
        # Reddit often provides separate audio/video streams. Fallback to merging them.
        candidates.append('bv*+ba/b')

    if 'best' not in candidates:
        candidates.append('best')

    return candidates


def _get_alternate_urls(video_url: str, platform: str) -> list[tuple[str, str]]:
    """Return equivalent URLs that yt-dlp is more likely to understand."""
    parsed = urlparse(video_url if '://' in video_url else f"https://{video_url}")
    host = parsed.netloc.split('@')[-1].split(':')[0].lower()
    alternates: list[tuple[str, str]] = []

    if platform == 'instagram' and (host == 'kkclip.com' or host.endswith('.kkclip.com') or host == 'kkinstagram.com' or host.endswith('.kkinstagram.com')):
        match = _KKCLIP_REEL_RE.search(parsed.path)
        if match:
            shortcode = match.group('shortcode')
            alternates.append((f"https://www.instagram.com/reel/{shortcode}/", "instagram-canonical"))

    return alternates


def _get_instagram_shortcode(video_url: str) -> str | None:
    parsed = urlparse(video_url if '://' in video_url else f"https://{video_url}")
    match = _KKCLIP_REEL_RE.search(parsed.path)
    return match.group('shortcode') if match else None


def _is_kkclip_host(host: str) -> bool:
    return (
        host == 'kkclip.com'
        or host.endswith('.kkclip.com')
        or host == 'kkinstagram.com'
        or host.endswith('.kkinstagram.com')
    )


def _looks_like_direct_video_url(url: str, content_type: str | None = None) -> bool:
    parsed = urlparse(url)
    lowered_path = parsed.path.lower()
    lowered_content_type = (content_type or '').lower().split(';', 1)[0].strip()
    return lowered_content_type.startswith('video/') or lowered_path.endswith(('.mp4', '.mov', '.webm', '.m4v'))


def _get_kkclip_probe_urls(video_url: str) -> list[str]:
    parsed = urlparse(video_url if '://' in video_url else f"https://{video_url}")
    probe_urls = [video_url]

    match = _KKCLIP_REEL_RE.search(parsed.path)
    if match:
        shortcode = match.group('shortcode')
        probe_urls.append(f"https://www.kkinstagram.com/reel/{shortcode}/")

    return list(dict.fromkeys(probe_urls))


def _probe_embed_media_url(probe_urls: list[str], source: str, body_fallback=None) -> str | None:
    """Fetch embed-fixer pages as Discord would and return the video they advertise."""
    headers = {
        'User-Agent': 'Discordbot/2.0',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,video/*;q=0.8,*/*;q=0.7',
    }

    for probe_url in probe_urls:
        try:
            response = requests.get(probe_url, headers=headers, allow_redirects=True, timeout=15, stream=True)
        except requests.RequestException as exc:
            logger.info("Failed to resolve %s embed media URL %s: %s", source, probe_url, exc)
            continue

        try:
            content_type = response.headers.get('content-type')
            if _looks_like_direct_video_url(response.url, content_type):
                logger.info("Resolved %s embed media URL %s -> %s", source, probe_url, response.url)
                return response.url

            if content_type and 'text/html' in content_type.lower():
                body = response.raw.read(200_000, decode_content=True).decode(response.encoding or 'utf-8', errors='ignore')
                for match in _META_MEDIA_RE.finditer(body):
                    media_url = match.group('url').replace('&amp;', '&')
                    if _looks_like_direct_video_url(media_url):
                        logger.info("Resolved %s meta media URL %s -> %s", source, probe_url, media_url)
                        return media_url
                media_url = body_fallback(body) if body_fallback else None
                if media_url:
                    logger.info("Resolved %s page media URL %s -> %s", source, probe_url, media_url)
                    return media_url
        finally:
            response.close()

    return None


def _resolve_kkclip_embed_media_url(video_url: str) -> str | None:
    parsed = urlparse(video_url if '://' in video_url else f"https://{video_url}")
    host = parsed.netloc.split('@')[-1].split(':')[0].lower()
    if not _is_kkclip_host(host):
        return None
    return _probe_embed_media_url(_get_kkclip_probe_urls(video_url), 'kkclip')


def _get_vxreddit_url(video_url: str) -> str | None:
    parsed = urlparse(video_url if '://' in video_url else f"https://{video_url}")
    host = parsed.netloc.split('@')[-1].split(':')[0].lower()
    if host not in ('reddit.com', 'redd.it') and not host.endswith('.reddit.com'):
        return None
    return f"https://vxreddit.com{parsed.path or '/'}"


def _find_reddit_inline_video_url(body: str) -> str | None:
    match = _REDDIT_INLINE_VIDEO_RE.search(body)
    return f"https://v.redd.it/{match.group('id')}/HLSPlaylist.m3u8" if match else None


def _resolve_reddit_embed_media_urls(video_url: str) -> tuple[list[str], str | None]:
    """Use vxreddit to find a post's video without Reddit's (now login-only) JSON API.

    Returns download candidates, preferring Reddit's own CDN over vxreddit's re-render,
    plus the v.redd.it video ID when known.
    """
    vxreddit_url = _get_vxreddit_url(video_url)
    if not vxreddit_url:
        return [], None

    media_url = _probe_embed_media_url([vxreddit_url], 'vxreddit', _find_reddit_inline_video_url)
    if not media_url:
        logger.info("vxreddit found no video for %s", vxreddit_url)
        return [], None

    candidates: list[str] = []
    vreddit_id = None
    # vxreddit either wraps the v.redd.it stream in its own render URL or hands back
    # Reddit's video-only fallback MP4 directly; either way the HLS master keeps the audio.
    stream_url = (parse_qs(urlparse(media_url).query).get('video_url') or [media_url])[0]
    match = _VREDDIT_ID_RE.match(stream_url)
    if match:
        vreddit_id = match.group('id')
        candidates.append(f"https://v.redd.it/{vreddit_id}/HLSPlaylist.m3u8")
    candidates.append(media_url)
    return list(dict.fromkeys(candidates)), vreddit_id


def _create_ydl_opts(
    format_selection: str,
    output_name: str | None = None,
    extractor_args: dict | None = None,
) -> dict:
    """Create yt-dlp options for a download attempt."""
    opts: dict[str, object] = {
        'format': format_selection,
        # Generic-extractor IDs can be a whole CDN URL; cap them so derived names stay under NAME_MAX.
        'outtmpl': f'{output_name}.%(ext)s' if output_name else '%(id).100B.%(ext)s',
        'merge_output_format': 'mp4',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'logger': _YTDLP_LOGGER,
    }
    if extractor_args:
        opts['extractor_args'] = extractor_args

    # Preserve existing sorting preference where it makes sense.
    if format_selection.startswith('bestvideo['):
        opts['format_sort'] = ['+codec:h264']
    elif 'filesize' in format_selection:
        opts['format_sort'] = ['+filesize', '+codec:h264']
    else:
        opts['format_sort'] = ['+codec:h264']

    # Enable remote-components support (EJS from npm) when a compatible JS runtime
    # is available (Deno or Bun) or when explicitly requested via environment.
    # This corresponds to passing --remote-components ejs:npm to yt-dlp.
    try:
        enable_remote = os.getenv('TIKBOT_ENABLE_REMOTE_COMPONENTS')
        has_runtime = shutil.which('deno') is not None or shutil.which('bun') is not None
        if (enable_remote and enable_remote.lower() in ('1', 'true', 'yes')) or has_runtime:
            opts['remote_components'] = ['ejs:github']
            logger.info("Enabled yt-dlp remote_components='ejs:github' (has_runtime=%s, env=%s)", has_runtime, enable_remote)
    except Exception:
        # Don't fail if shutil or env checks misbehave for any reason
        logger.error('Could not determine JS runtime availability for remote components', exc_info=True)

    # Netscape-format cookies for sites that now require a login (Reddit needs a reddit_session cookie).
    cookies_file = os.getenv('TIKBOT_COOKIES_FILE')
    if cookies_file:
        if os.path.isfile(cookies_file):
            opts['cookiefile'] = cookies_file
        else:
            logger.warning("TIKBOT_COOKIES_FILE '%s' does not exist; continuing without cookies", cookies_file)

    impersonate = os.getenv('TIKBOT_IMPERSONATE')
    if impersonate:
        try:
            normalized = impersonate.strip().lower()
            opts['impersonate'] = ImpersonateTarget.from_str(normalized)
            logger.info("Enabled yt-dlp impersonation=%s", normalized)
        except ValueError as exc:
            logger.warning("Invalid TIKBOT_IMPERSONATE value '%s': %s", impersonate, exc)

    return opts


def _compact_error_message(error: Exception) -> str:
    message = str(error).replace("ERROR: ", "").strip()
    marker = "please report this issue"
    lower_message = message.lower()
    if marker in lower_message:
        cutoff = lower_message.index(marker)
        message = message[:cutoff].rstrip(" ;.")
    return message.splitlines()[0] if message else "unknown error"


def _is_auth_error(error) -> bool:
    """Login-required errors won't change with another format or a retry."""
    if not error:
        return False
    lowered = str(error).lower()
    return (
        'authentication is required' in lowered
        or 'login required' in lowered
        or 'log in for access' in lowered
        or 'sign in to confirm' in lowered
        or 'please sign in' in lowered
    )


def _attempt_download(
    video_url: str,
    attempted_formats: list[str],
    label: str | None = None,
    output_name: str | None = None,
    extractor_args: dict | None = None,
    format_candidates: list[str] | None = None,
):
    result = None
    last_exception: Exception | None = None
    selected_format: str | None = None

    candidates = format_candidates if format_candidates is not None else _get_format_candidates(video_url)
    for format_selection in candidates:
        reported_format = f"{format_selection} ({label})" if label else format_selection
        attempted_formats.append(reported_format)
        ydl_opts = _create_ydl_opts(format_selection, output_name, extractor_args=extractor_args)
        logger.debug("Attempting download with format '%s' for url %s", format_selection, video_url)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                result = ydl.extract_info(video_url, download=True)
                logger.info("Download succeeded with format '%s' for url %s", format_selection, video_url)
                selected_format = reported_format
                last_exception = None
                break
        except DownloadError as ex:
            logger.warning(
                "Download attempt failed (format=%s, label=%s): %s",
                format_selection,
                label or "direct",
                _compact_error_message(ex),
            )
            last_exception = ex
            if _is_auth_error(ex):
                break
        except Exception as ex:  # Catch-all to ensure retries on unexpected errors.
            logger.error("Unexpected error during download with format '%s' for url %s: %s", format_selection, video_url, ex)
            last_exception = ex

    return result, selected_format, last_exception


def _resolve_downloaded_filepath(video: dict) -> str | None:
    requested_downloads = video.get('requested_downloads') or []
    if requested_downloads:
        filepath = requested_downloads[0].get('filepath') or requested_downloads[0].get('filename')
        if filepath:
            return filepath
    filepath = video.get('_filename')
    if filepath:
        return filepath
    if video.get('id'):
        return f"{video['id']}.mp4"
    return None


def _normalize_downloaded_extension(video: dict, filepath: str) -> str:
    ext = None
    requested_downloads = video.get('requested_downloads') or []
    if requested_downloads:
        ext = requested_downloads[0].get('ext')
    ext = ext or video.get('ext')

    if ext in (None, '', 'unknown_video') and filepath.endswith('.unknown_video'):
        renamed = filepath.rsplit('.', 1)[0] + '.mp4'
        try:
            os.replace(filepath, renamed)
            logger.info("Renamed %s to %s based on unknown_video extension", filepath, renamed)
            return renamed
        except OSError as exc:
            logger.warning("Failed to rename %s to %s: %s", filepath, renamed, exc)
            return filepath

    return filepath


def _metadata_value_has_video(value) -> bool | None:
    if value is None:
        return None
    return str(value).lower() not in ('', 'none', 'unknown')


def _downloaded_file_has_video(video: dict, filepath: str) -> bool:
    requested_formats = video.get('requested_formats') or []
    if requested_formats:
        return any(_metadata_value_has_video(fmt.get('vcodec')) for fmt in requested_formats)

    requested_downloads = video.get('requested_downloads') or []
    for requested_download in requested_downloads:
        has_video = _metadata_value_has_video(requested_download.get('vcodec'))
        if has_video is not None:
            return has_video

    has_video = _metadata_value_has_video(video.get('vcodec'))
    if has_video is not None:
        return has_video

    try:
        probe = ffmpeg.probe(filepath)
        return any(stream.get('codec_type') == 'video' for stream in probe.get('streams', []))
    except Exception as exc:
        logger.warning("Failed to probe downloaded file for video streams (%s): %s", filepath, exc)
        return False


def download(videoUrl: str, detect_repost: bool = True):
    response = {
        'fileName': '',
        'duration': 0,
        'messages': '',
        'videoId': '',
        'platform': normalize_platform(videoUrl),
        'repost': False,
        'repostOriginalMesssageId': '',
        'attemptedFormats': [],
        'selectedFormat': None,
        'lastError': None,
    }

    logger.info("Starting download for url %s", videoUrl)
    if response['platform'] == 'tiktok' and not os.getenv('TIKBOT_IMPERSONATE'):
        logger.info(
            "TikTok downloads often require yt-dlp impersonation; set TIKBOT_IMPERSONATE=chrome-120 or similar "
            "(see `python -m yt_dlp --list-impersonate-targets`)"
        )

    attempted_formats = []
    download_method = "yt-dlp"
    canonical_video_id = None
    result, selected_format, last_exception = _attempt_download(videoUrl, attempted_formats)

    if response['platform'] == 'tiktok' and result is not None:
        video = result['entries'][0] if 'entries' in result else result
        downloaded_filepath = _resolve_downloaded_filepath(video) if isinstance(video, dict) else None
        duration = video.get('duration') if isinstance(video, dict) else None
        file_missing = not downloaded_filepath or not os.path.exists(downloaded_filepath)
        file_empty = bool(downloaded_filepath) and os.path.exists(downloaded_filepath) and os.path.getsize(downloaded_filepath) == 0
        lacks_video = not file_missing and not file_empty and not _downloaded_file_has_video(video, downloaded_filepath)
        if file_missing or file_empty or lacks_video or not duration:
            logger.warning(
                "TikTok direct download produced no usable video (missing=%s, empty=%s, lacks_video=%s, duration=%s); retrying fallbacks",
                file_missing,
                file_empty,
                lacks_video,
                duration,
            )
            if downloaded_filepath and os.path.exists(downloaded_filepath):
                try:
                    os.remove(downloaded_filepath)
                except OSError:
                    logger.warning("Failed to remove unusable TikTok download %s", downloaded_filepath, exc_info=True)
            result = None
            selected_format = None
            last_exception = last_exception or Exception("TikTok direct download produced no usable video")

    if result is None and response['platform'] == 'youtube':
        logger.info("Direct YouTube download failed; retrying with web_embedded player client")
        result, selected_format, last_exception = _attempt_download(
            videoUrl,
            attempted_formats,
            label='web-embedded',
            extractor_args={'youtube': {'player_client': ['web_embedded']}},
            format_candidates=_YOUTUBE_WEB_EMBEDDED_FORMATS,
        )
        if result is not None:
            download_method = "yt-dlp-web-embedded"

    if result is None and response['platform'] == 'instagram':
        embed_media_url = _resolve_kkclip_embed_media_url(videoUrl)
        if embed_media_url:
            result, selected_format, last_exception = _attempt_download(
                embed_media_url,
                attempted_formats,
                label='kkclip-embed-media'
            )
            if result is not None:
                download_method = "yt-dlp-kkclip-embed-media"
                # The CDN URL's ID is unstable and long; key reposts on the reel shortcode instead.
                canonical_video_id = _get_instagram_shortcode(videoUrl)

    if result is None and response['platform'] == 'reddit':
        embed_media_urls, vreddit_id = _resolve_reddit_embed_media_urls(videoUrl)
        for embed_media_url in embed_media_urls:
            logger.info("Direct Reddit download failed; retrying with vxreddit-resolved URL %s", embed_media_url)
            result, selected_format, last_exception = _attempt_download(
                embed_media_url,
                attempted_formats,
                label='vxreddit-embed-media',
                # The generic extractor would name every HLS master "HLSPlaylist".
                output_name=vreddit_id,
            )
            if result is not None:
                download_method = "yt-dlp-vxreddit-embed-media"
                canonical_video_id = vreddit_id
                break

    if result is None:
        for alternate_url, alternate_label in _get_alternate_urls(videoUrl, response['platform']):
            logger.info("Direct download failed; retrying with alternate URL %s", alternate_url)
            result, selected_format, last_exception = _attempt_download(
                alternate_url,
                attempted_formats,
                label=alternate_label
            )
            if result is not None:
                download_method = f"yt-dlp-{alternate_label}"
                break

    if result is None and response['platform'] == 'tiktok':
        embed_url = get_tiktok_embed_url(videoUrl)
        if embed_url:
            logger.info("Direct TikTok download failed; retrying with embed URL %s", embed_url)
            download_method = "yt-dlp-embed"
            result, selected_format, last_exception = _attempt_download(
                embed_url,
                attempted_formats,
                label='embed'
            )
        if result is None:
            attempted_formats.append("embed-playwright")
            logger.info("Attempting TikTok download via Playwright fallback")
            download_result = download_tiktok_embed_video_playwright(videoUrl)
            if download_result:
                result = {
                    "id": download_result.get("video_id") or "",
                    "_filename": download_result["file_path"],
                }
                selected_format = "embed-playwright"
                download_method = "playwright"
                last_exception = None
            else:
                logger.warning("Playwright fallback did not produce a downloadable media response")
                last_exception = last_exception or Exception("Playwright embed download failed")

    if result is None:
        if last_exception:
            logger.error(
                "All download attempts failed for url %s. Tried formats: %s",
                videoUrl,
                attempted_formats,
                exc_info=(type(last_exception), last_exception, last_exception.__traceback__)
            )
            response['lastError'] = str(last_exception)
        response['messages'] = 'Error: Download Failed'
        response['attemptedFormats'] = attempted_formats
        return response

    if 'entries' in result:
        try:
            # Return just the first item
            video = result['entries'][0]
            # Can be a playlist or a list of videos
            if(len(result['entries']) > 1):
                response['messages'] = 'Info: More than 1 result found. Returning the first video found.'
        except:
            response['messages'] = 'Error: Download Failed - something went very poorly handling a playlist response.'
            return response
    else:
        # Just a video
        video = result

    if('duration' in video):
        response['duration'] = video['duration']
    response['videoId'] = canonical_video_id or video['id']

    downloaded_filepath = _resolve_downloaded_filepath(video)
    if not downloaded_filepath or not os.path.exists(downloaded_filepath):
        response['messages'] = 'Error: Download Failed'
        response['attemptedFormats'] = attempted_formats
        response['selectedFormat'] = selected_format
        response['lastError'] = response['lastError'] or 'Downloaded file was not created'
        return response

    response['fileName'] = _normalize_downloaded_extension(video, downloaded_filepath)

    if detect_repost:
        try:
            reposted = doesPostExist(response['videoId'], response['platform'])
            if reposted is None and response['platform'] != 'unknown':
                reposted = doesPostExist(response['videoId'], 'MattIsLazy')
            if reposted is not None:
                logger.debug("Trying repost detection with response %s", reposted)
                repostUserId = reposted[0]
                logger.debug("Got repost user id %s", repostUserId)
                repostTime = reposted[1]
                repostTimeTimezone = datetime_from_utc_to_local(repostTime)
                if repostUserId != '':
                    response['messages'] = f'This is a repost! Originally posted at {repostTimeTimezone.strftime("%d/%m/%Y %H:%M:%S")}'
                    response['repost'] = True
                    response['repostOriginalMesssageId'] = reposted[2]
        except Exception as e:
            # Don't die for repost detection
            logger.error("Exception trying to do repost detection", exc_info=(type(e), e, e.__traceback__))

    if response['platform'] == 'tiktok':
        if response['messages']:
            response['messages'] = f"{response['messages']} (downloaded via {download_method})"
        else:
            response['messages'] = f"Info: Downloaded via {download_method}"

    response['attemptedFormats'] = attempted_formats
    response['selectedFormat'] = selected_format
    response['lastError'] = str(last_exception) if last_exception else None

    return response


def download_with_retries(
    video_url: str,
    retries: int = 4,
    retry_multiplier: int | None = None,
    on_retry=None,
    detect_repost: bool = True,
):
    if retry_multiplier is None:
        retry_multiplier = int(os.getenv('TIKBOT_RETRY_MULTI') or '1')

    attempt = 1
    response = None
    while attempt <= retries:
        try:
            response = download(video_url, detect_repost=detect_repost)
            messages = response.get('messages', '')
            if messages.startswith("Error") and _is_auth_error(response.get('lastError')):
                logger.warning("Not retrying download; site requires authentication (set TIKBOT_COOKIES_FILE)")
                return response
            if messages.startswith("Error") and attempt < retries:
                if on_retry:
                    on_retry(attempt, response)
                logger.warning("Retrying download (attempt %s/%s) after error: %s", attempt, retries, messages)
                time.sleep(retry_multiplier * attempt)
                attempt += 1
                continue
            return response
        except Exception as exc:
            logger.exception("Download attempt %s/%s raised an exception", attempt, retries)
            if attempt == retries:
                raise
            attempt += 1

    return response

def _list_from_options_callback(option, value, parser, append=True, delim=',', process=str.strip):
    # append can be True, False or -1 (prepend)
    current = getattr(parser.values, option.dest) if append else []
    value = list(filter(None, [process(value)] if delim is None else map(process, value.split(delim))))
    setattr(
        parser.values, option.dest,
        current + value if append is True else value + current)

def datetime_from_utc_to_local(utc_datetime: datetime):
    timezone = os.getenv('TIKBOT_TIMEZONE') or 'UTC'
    return utc_datetime.astimezone(tz=ZoneInfo(timezone))
