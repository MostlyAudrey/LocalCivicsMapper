-- v1.13  Data fix (no schema change): merge CivicClerk agenda-packet staff reports that were split into
--        several records.
--
-- Older packets (Woodland 2015-2018) repeat a report's cover page, or the whole report, back to back. The old
-- split_packet() started a new record at every cover page, so one staff report became 2-7 records with the
-- same meeting, title and item number (224 reports -> 578 records, all PROCESSED). split_packet() now merges
-- them. This fixes the rows already stored. Re-crawling would not fix them, because packets already in the
-- DB are skipped.
--
-- For each (tenant, event, title) group, keep the record with the longest text. Move its siblings' event
-- links, involvements, affiliations, votes and LLM-call telemetry onto it, then delete the siblings. Where the
-- keeper already has the same link, the sibling's copy is dropped. Touched entities are marked bio-dirty so
-- Stage 3 recounts their sources.
BEGIN;

CREATE TEMP TABLE packet_dupes ON COMMIT DROP AS
WITH frag AS (
    SELECT id, doc_meta->>'tenant' AS tenant, doc_meta->>'event_id' AS ev, title, length(full_text) AS len
    FROM TB_Article
    WHERE doc_meta->>'platform' = 'civicclerk' AND doc_meta->>'kind' = 'packet_staff_report'
), ranked AS (
    SELECT id,
           first_value(id) OVER (PARTITION BY tenant, ev, title ORDER BY len DESC, id) AS keeper,
           count(*)        OVER (PARTITION BY tenant, ev, title)                       AS n
    FROM frag
)
SELECT id AS dupe_id, keeper AS keeper_id FROM ranked WHERE n > 1 AND id <> keeper;

-- articles <-> events
INSERT INTO TB_Article_Event (article_id, event_id)
SELECT d.keeper_id, ae.event_id
FROM TB_Article_Event ae JOIN packet_dupes d ON d.dupe_id = ae.article_id
ON CONFLICT DO NOTHING;

-- entities touched (for the bio dirty flag below)
CREATE TEMP TABLE packet_dupe_entities ON COMMIT DROP AS
SELECT DISTINCT ee.entity_id FROM TB_Entity_Event ee JOIN packet_dupes d ON d.dupe_id = ee.source_article_id;

-- involvements: one per (entity, event) onto the keeper, unless the keeper already has it
UPDATE TB_Entity_Event ee SET source_article_id = d.keeper_id
FROM packet_dupes d
WHERE ee.source_article_id = d.dupe_id
  AND ee.id = (SELECT min(x.id) FROM TB_Entity_Event x JOIN packet_dupes dx ON dx.dupe_id = x.source_article_id
               WHERE dx.keeper_id = d.keeper_id AND x.entity_id = ee.entity_id AND x.event_id = ee.event_id)
  AND NOT EXISTS (SELECT 1 FROM TB_Entity_Event k
                  WHERE k.source_article_id = d.keeper_id AND k.entity_id = ee.entity_id AND k.event_id = ee.event_id);

-- votes (normally from minutes, not packets; kept for completeness)
UPDATE TB_Vote_Motion vm SET source_article_id = d.keeper_id
FROM packet_dupes d
WHERE vm.source_article_id = d.dupe_id
  AND vm.id = (SELECT min(x.id) FROM TB_Vote_Motion x JOIN packet_dupes dx ON dx.dupe_id = x.source_article_id
               WHERE dx.keeper_id = d.keeper_id AND x.measure_id = vm.measure_id AND x.motion_text = vm.motion_text)
  AND NOT EXISTS (SELECT 1 FROM TB_Vote_Motion k
                  WHERE k.source_article_id = d.keeper_id AND k.measure_id = vm.measure_id
                    AND k.motion_text = vm.motion_text);

UPDATE TB_Entity_Affiliation a SET source_article_id = d.keeper_id
FROM packet_dupes d WHERE a.source_article_id = d.dupe_id;

UPDATE TB_LLM_Call c SET article_id = d.keeper_id
FROM packet_dupes d WHERE c.article_id = d.dupe_id;

UPDATE TB_Entity SET bio_is_dirty = TRUE WHERE id IN (SELECT entity_id FROM packet_dupe_entities);

-- remaining sibling links (duplicates of the keeper's) go with the articles (ON DELETE CASCADE)
DELETE FROM TB_Article WHERE id IN (SELECT dupe_id FROM packet_dupes);

COMMIT;
