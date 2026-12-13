-- v2.2  Admin "Add articles": queue hand-picked links (or pasted text) for papers we don't crawl.
--
-- ADD_ARTICLES params: {"urls": [text], "source_id": int|null, "pasted": {"url", "title", "text", "published_at"}|null}
-- The worker fetches each link once (politely) and stores it PENDING; the result lists what happened per link.
BEGIN;

ALTER TABLE TB_Worker_Command DROP CONSTRAINT IF EXISTS tb_worker_command_command_check;
ALTER TABLE TB_Worker_Command ADD CONSTRAINT tb_worker_command_command_check CHECK (command IN (
    'CRAWL_NOW', 'BACKFILL', 'STOP_CRAWL', 'CANCEL_PROCESSING', 'SYNTHESIZE_BIOS', 'REGENERATE_BIO',
    'BURST', 'STOP_BURST',
    'ASSIGN_SIDES',  -- params: {"limit": int, "max_spend_usd": float, "event_id": int}
    'ADD_ARTICLES'   -- params: see above
));

COMMIT;
