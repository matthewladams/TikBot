# TikBot
 A super simple Discord bot designed for helping you share TikToks without actually having to have your friends open TikTok.
 
 TikBot will download any TikTok (or other supported link in yt_dlp) linked in a Discord channel it is in, and post the video file directly. 
 In cases where the file is too large for Discord's free tier, the video will be compressed to fit first.
 
 # Installation & Usage
 Requirements: Python 3.11+ (required by current yt-dlp)
 
 1. Set Discord access token into ```.env``` as ```TOKEN=$yourTokenGoesHere```
 
 2. Add the bot to the Discord server you wish to run it in.
 
 3. Setup any channel in the Discord server with a name starting with ```tik-tok```
 
 4. Ensure the bot has permission to post attachments and messages in the channel.
 
 5. Install required packages with ```pip install -r requirements.txt ```
 
 6. Run the bot ```python main.py```

## Versioning
TikBot includes an application version in its Discord presence, shown as `Playing doomscrolling | vX.Y.Z` by default.

Version resolution works like this:

1. If `TIKBOT_VERSION` is set, TikBot uses that value.
2. If the current commit is tagged like `v1.2.3`, TikBot uses `1.2.3`.
3. Otherwise, TikBot derives a version from git history as `1.<commit-count>.0`.
4. If git metadata is unavailable, it falls back to the seeded default in [`version.py`](/Users/matthewadams/Developer/TikBot/version.py), currently `1.96.0`.

The Docker build and GitHub Actions publish workflow pass the resolved version into the container image automatically, so the running bot keeps the same version string even without a `.git` directory in the container.

If you want to change the text before the version suffix, set `TIKBOT_STATUS_TEXT` in `.env`. For example: `TIKBOT_STATUS_TEXT=tik-tok channels`.

## Docker & Deno support
The provided `Dockerfile` builds the bot on a slim Python image and also installs `ffmpeg` and the Deno JavaScript runtime.

Note: The container image includes Deno so the bot can optionally use Deno to run yt-dlp remote components.

## Docker Hub publishing from GitHub Actions
This repo includes a GitHub Actions workflow to build and push the Docker image to Docker Hub on pushes to `master`, and on version tags like `v1.2.3`.

Setup in GitHub:
1. Create Docker Hub credentials (use a personal access token).
2. Add repo secrets:
   - `DOCKERHUB_USERNAME`
   - `DOCKERHUB_TOKEN`
3. Add a repo variable:
   - `DOCKERHUB_REPOSITORY` (example: `yourname/tikbot`)


## Reddit (and other login-only sites)
Reddit now refuses anonymous API access for many posts (`Account authentication is required`). When that happens TikBot looks the post up on [vxreddit](https://vxreddit.com) and downloads the video straight from Reddit's `v.redd.it` CDN, so no login is needed. This depends on vxreddit staying up.

Optionally, you can instead point `TIKBOT_COOKIES_FILE` at a Netscape `cookies.txt` exported from a browser logged into Reddit (it must include `reddit_session`). In Docker, mount it from a writable volume, because yt-dlp saves refreshed cookies back to the file.

## Automatic Domain Configuration
By default the bot will post where a link is from ```'youtube', 'tiktok', 'instagram', 'reddit', 'redd.it'```, or if a 🤖 emoji is included in the message.

If you'd like to modify this list, you can set the ```TIKBOT_AUTO_DOMAINS``` environment variable in ```.env```. Supply a space separated list. 

For example to add Twitter to the automatic set of posts

```TIKBOT_AUTO_DOMAINS=youtube tiktok instagram reddit redd.it twitter```

## Extra Config
### Repost Detection
The bot is capable of detecing reposts if supplied with postgres database credentials. 
Set ```DB_NAME, DB_HOST, DB_USER, DB_PASS, TIKBOT_TIMEZONE`` in ```.env```. Timezone is the IANA name

Only a single table is used, see ```maintenance/create_posts_table.sql``` for a create script for the table.

### Silent Mode
For domains with a mix of supported and unsupported content (e.g. Twitter), you may want the bot to try to post items, but only send a message if it actually gets a video to post.
Set the domains you want this behaviour on as a space separated list in the ```TIKBOT_SILENT_DOMAINS``` environment variable.

For example to only post Twitter videos and have the bot not show anything for text tweets:

```TIKBOT_SILENT_DOMAINS=twitter```

Note that this will also suppress any other messages (aside from repost detection) for these domains as well. Errors will still be logged to the console however.

### Chat (Local LLM — DMs & `@TikBot` Mentions)
TikBot can hold conversations in DMs and whenever someone `@mentions` it in a server channel, backed by any OpenAI-compatible `/v1/chat/completions` server (such as Ollama running on a LAN or Tailscale host). Conversation history is persisted in Postgres in the `dm_messages` table (auto-created on first use; see `maintenance/create_dm_messages_table.sql`), scoped per user in DMs and per channel for server mentions.

Configure these environment variables:
- `TIKBOT_LLM_BASE_URL`: Base URL for the OpenAI-compatible API (e.g. `http://100.x.y.z:11434/v1`).
- `TIKBOT_LLM_MODEL`: Model name to request (e.g. `qwen3.5:9b`, `gemma4:12b`, or `mistral-nemo:12b`).
- `TIKBOT_DM_ALLOWED_USERS` (optional): Comma- or space-separated Discord numeric user IDs to restrict chat access. When unset or empty, anyone can DM or `@mention` the bot.
- `TIKBOT_LLM_SYSTEM_PROMPT` (optional): System prompt defining the bot's persona (supports `{current_date}` placeholder).
- `TIKBOT_LLM_REASONING_EFFORT` (optional): Forwarded as `reasoning_effort` in `/chat/completions` (e.g. `none` to disable thinking on models like `qwen3.5:9b` or `gemma4:12b`).
- `TIKBOT_LLM_MAX_HISTORY` (optional): Number of previous messages loaded from Postgres per turn (default `20`).
- `TIKBOT_LLM_TIMEOUT` (optional): Request timeout in seconds (default `60`).
- `TIKBOT_LLM_COMPRESSION_MESSAGES` (optional): Generate custom LLM compression notices concurrently with `ffmpeg` using video size/platform and recent Postgres post stats for the poster (defaults to `true` whenever LLM is configured; falls back to `compressionMessages.py` on error/timeout).
- `TIKBOT_LLM_COMPRESSION_TIMEOUT` (optional): Timeout in seconds for LLM compression notices (default `15`).
- `TIKBOT_LLM_API_KEY` (optional): Bearer token sent in the `Authorization` header if your endpoint requires auth.

Send `!reset` (or `!clear`) in a DM or `@TikBot !reset` in a channel to wipe saved conversation history. DMs starting with `🎵` continue to convert links to MP3.

 # Notes
 Not recommended to be available as a public bot due to the bandwidth and processing requirements of downloading and encoding videos.
