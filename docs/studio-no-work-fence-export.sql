-- Prints a script that puts every Studio closure fence back into a restored database.
-- See studio-no-work-fence-rollout.md ("Restoring a backup without losing the fence").
--
--   psql -X -At "$LIVE_URL" -f docs/studio-no-work-fence-export.sql > studio-fence-replay.sql
--   psql -X -v ON_ERROR_STOP=1 "$ISOLATED_RESTORE_URL" -f studio-fence-replay.sql
--
-- The output holds private records: keep it with the backups, never in a repository.
-- The replay writes nothing that is already there, and fails unless every fence ends in place.
WITH closures AS (
  SELECT c.id, c.job_id, c.evidence_sha256, to_jsonb(c)::text AS record, j.intake_status,
         c.evidence -> 'request' ->> 'id' AS request_id,
         (SELECT count(*) FROM ergo_bot_storytime_closedqueueintent t WHERE t.closure_id = c.id) AS tombstones
    FROM ergonaut_bots_studiobridgeclosure c
    JOIN ergonaut_bots_studiobridgejob j ON j.id = c.job_id
),
script (part, key, line) AS (
  -- Tombstones commit on their own, so the queue stays fenced even if a record cannot be put back.
  SELECT 10, '', 'BEGIN;'
  UNION ALL
  SELECT 11, t.intent_id, format(
    'INSERT INTO ergo_bot_storytime_closedqueueintent (created_at, updated_at, intent_id, closure_id) '
    'SELECT %L, %L, %L, %L WHERE NOT EXISTS '
    '(SELECT 1 FROM ergo_bot_storytime_closedqueueintent WHERE intent_id = %L);',
    t.created_at, t.updated_at, t.intent_id, t.closure_id, t.intent_id)
    FROM ergo_bot_storytime_closedqueueintent t
  UNION ALL SELECT 12, '', 'COMMIT;'
  UNION ALL SELECT 20, '', 'BEGIN;'
  UNION ALL
  SELECT 21, c.id::text, format(
    'UPDATE ergonaut_bots_studiobridgeintent SET state = ''closed_no_work'', closed_out = true, '
    'reconciliation_required = false WHERE job_id = %L '
    'AND NOT EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = %L);',
    c.job_id, c.job_id)
    FROM closures c
  UNION ALL
  SELECT 22, c.id::text, format(
    'UPDATE ergonaut_bots_studiobridgejob SET status = ''closed_no_work'', intake_status = %L, '
    'last_error_code = '''', last_error_message = '''' WHERE id = %L '
    'AND NOT EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = %L);',
    c.intake_status, c.job_id, c.job_id)
    FROM closures c
  UNION ALL
  SELECT 23, c.id::text, format(
    'INSERT INTO ergonaut_bots_studiobridgeclosure '
    'SELECT * FROM jsonb_populate_record(NULL::ergonaut_bots_studiobridgeclosure, %L::jsonb) '
    'WHERE NOT EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = %L);',
    c.record, c.job_id)
    FROM closures c
  UNION ALL SELECT 24, '', 'COMMIT;'
  UNION ALL
  SELECT 30, c.id::text, format(
    'DO $check$ BEGIN IF '
    'NOT EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure '
    'WHERE id = %L AND job_id = %L AND evidence_sha256 = %L) '
    'OR NOT EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgejob WHERE id = %L AND status = ''closed_no_work'') '
    'OR EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeintent i WHERE i.job_id = %L '
    'AND (i.state <> ''closed_no_work'' OR NOT i.closed_out OR NOT EXISTS '
    '(SELECT 1 FROM ergonaut_bots_studiobridgequeuebinding b WHERE b.original_intent_id = i.intent_id))) '
    'OR (SELECT count(*) FROM ergo_bot_storytime_closedqueueintent WHERE closure_id = %L) <> %s '
    'THEN RAISE EXCEPTION ''Studio fence not restored for closure %%'', %L; END IF; '
    'IF EXISTS (SELECT 1 FROM django_ergo_externalservicerequest WHERE id = %L '
    'AND status IN (''admitted'', ''running'', ''awaiting_approval'')) '
    'THEN RAISE EXCEPTION ''the intake request of closure %% is still open'', %L; END IF; END $check$;',
    c.id, c.job_id, c.evidence_sha256, c.job_id, c.job_id, c.id, c.tombstones, c.id, c.request_id, c.id)
    FROM closures c
  UNION ALL
  SELECT 40, '',
    'DO $check$ BEGIN IF (SELECT count(*) FROM pg_trigger WHERE tgenabled = ''O'' '
    'AND (tgname LIKE ''studio\_%\_guard'' OR tgname LIKE ''storytime\_%\_fence'')) <> 10 '
    'THEN RAISE EXCEPTION ''Studio fence triggers are missing or disabled''; END IF; END $check$;'
  UNION ALL
  SELECT 50, '', format(
    'SELECT %L AS studio_fence_verified;',
    (SELECT count(*) FROM closures) || ' closures, '
    || (SELECT count(*) FROM ergo_bot_storytime_closedqueueintent) || ' tombstones')
)
SELECT line FROM script ORDER BY part, key;
