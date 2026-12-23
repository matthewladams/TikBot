import psycopg2
from dotenv import load_dotenv
import os
from datetime import datetime

# Matches posts."videoId" varchar(50); longer IDs would abort the insert.
VIDEO_ID_MAX_LENGTH = 50
DM_USER_ID_MAX_LENGTH = 50
DM_ROLE_MAX_LENGTH = 20

CREATE_DM_MESSAGES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS public.dm_messages
(
    "messageId" bigint NOT NULL GENERATED ALWAYS AS IDENTITY ( INCREMENT 1 START 1 MINVALUE 1 MAXVALUE 9223372036854775807 CACHE 1 ),
    "userId" character varying(50) COLLATE pg_catalog."default" NOT NULL,
    role character varying(20) COLLATE pg_catalog."default" NOT NULL,
    content text COLLATE pg_catalog."default" NOT NULL,
    "createdAt" timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT dm_message_id PRIMARY KEY ("messageId")
)
"""

CREATE_DM_MESSAGES_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_dm_messages_user_id_message_id
    ON public.dm_messages ("userId", "messageId" DESC)
"""

conn = None
_dm_table_ready = False

def _connect():
	host = os.getenv('DB_HOST')
	dbUser = os.getenv('DB_USER')
	dbPass = os.getenv('DB_PASS')
	dbName = os.getenv('DB_NAME')
	return psycopg2.connect(f"host={host} dbname={dbName} user={dbUser} password={dbPass}")

try:
	load_dotenv()
	conn = _connect()
except Exception as e:
    print("Cannot load DB details, repost detection will not be available: " + str(e))

def _get_connection():
	global conn
	if conn is None or conn.closed:
		conn = _connect()
	return conn

def _run(query, params=None, fetch=False, fetch_all=False):
	connection = _get_connection()
	try:
		with connection.cursor() as cur:
			if params is None:
				cur.execute(query)
			else:
				cur.execute(query, params)
			if fetch_all:
				result = cur.fetchall()
			elif fetch:
				result = cur.fetchone()
			else:
				result = None
		connection.commit()
		return result
	except Exception:
		# Without a rollback the shared connection stays in an aborted transaction and every later query fails.
		try:
			connection.rollback()
		except Exception:
			connection.close()
		raise

def _normalize_video_id(videoId):
	return str(videoId)[:VIDEO_ID_MAX_LENGTH]

def _normalize_dm_user_id(userId):
	return str(userId)[:DM_USER_ID_MAX_LENGTH]

def _normalize_dm_role(role):
	return str(role)[:DM_ROLE_MAX_LENGTH]

def ensureDmMessagesTable():
	global _dm_table_ready
	connection = _get_connection()
	try:
		with connection.cursor() as cur:
			cur.execute(CREATE_DM_MESSAGES_TABLE_SQL)
			cur.execute(CREATE_DM_MESSAGES_INDEX_SQL)
		connection.commit()
		_dm_table_ready = True
	except Exception:
		try:
			connection.rollback()
		except Exception:
			connection.close()
		raise

def _ensure_dm_table():
	if not _dm_table_ready:
		ensureDmMessagesTable()

def savePost(userId, postId, platform, messageId):
	_run("INSERT INTO posts (\"userId\", \"videoId\", \"platform\", \"postDateTime\", \"discordMessageId\") VALUES (%s, %s, %s, %s, %s)", (userId, _normalize_video_id(postId), platform, datetime.now(tz=None), messageId))

def doesPostExist(videoId, platform):
	result = _run("SELECT \"userId\", \"postDateTime\", \"discordMessageId\" FROM posts WHERE \"videoId\"=(%s) AND \"platform\"=(%s) ORDER BY \"postId\" DESC LIMIT 1", (_normalize_video_id(videoId), platform), fetch=True)
	print("Heres the result:")
	print(result)
	return result

def getUserPostStats(userId):
	row = _run(
		"SELECT "
		"COUNT(*) FILTER (WHERE \"postDateTime\" >= NOW() - INTERVAL '24 hours'), "
		"COUNT(*) FILTER (WHERE \"postDateTime\" >= NOW() - INTERVAL '7 days'), "
		"COUNT(*) "
		"FROM posts WHERE \"userId\"=(%s)",
		(str(userId),),
		fetch=True,
	)
	if not row:
		return {"last_24h": 0, "last_7d": 0, "all_time": 0}
	return {
		"last_24h": int(row[0] or 0),
		"last_7d": int(row[1] or 0),
		"all_time": int(row[2] or 0),
	}

def saveDmMessage(userId, role, content):
	_ensure_dm_table()
	_run(
		"INSERT INTO public.dm_messages (\"userId\", role, content, \"createdAt\") VALUES (%s, %s, %s, %s)",
		(_normalize_dm_user_id(userId), _normalize_dm_role(role), str(content), datetime.now(tz=None)),
	)

def getRecentDmMessages(userId, limit=20):
	if limit <= 0:
		return []
	_ensure_dm_table()
	rows = _run(
		"SELECT role, content FROM public.dm_messages WHERE \"userId\"=(%s) ORDER BY \"messageId\" DESC LIMIT (%s)",
		(_normalize_dm_user_id(userId), int(limit)),
		fetch_all=True,
	) or []
	return [{"role": row[0], "content": row[1]} for row in reversed(rows)]

def clearDmMessages(userId):
	_ensure_dm_table()
	_run(
		"DELETE FROM public.dm_messages WHERE \"userId\"=(%s)",
		(_normalize_dm_user_id(userId),),
	)
