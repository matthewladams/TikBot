CREATE TABLE IF NOT EXISTS public.dm_messages
(
    "messageId" bigint NOT NULL GENERATED ALWAYS AS IDENTITY ( INCREMENT 1 START 1 MINVALUE 1 MAXVALUE 9223372036854775807 CACHE 1 ),
    "userId" character varying(50) COLLATE pg_catalog."default" NOT NULL,
    role character varying(20) COLLATE pg_catalog."default" NOT NULL,
    content text COLLATE pg_catalog."default" NOT NULL,
    "createdAt" timestamp without time zone NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT dm_message_id PRIMARY KEY ("messageId")
);

CREATE INDEX IF NOT EXISTS idx_dm_messages_user_id_message_id
    ON public.dm_messages ("userId", "messageId" DESC);
