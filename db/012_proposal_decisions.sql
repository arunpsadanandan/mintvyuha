-- What was applied when a proposal was approved (FSD AGT-093, AGT-094). Safe to run more than once.
ALTER TABLE usr.proposals ADD COLUMN IF NOT EXISTS applied_value numeric;      -- differs from new_value after "approve with edit"
ALTER TABLE usr.proposals ADD COLUMN IF NOT EXISTS version_table text;         -- where the new version was created
ALTER TABLE usr.proposals ADD COLUMN IF NOT EXISTS version_id    bigint;
ALTER TABLE usr.proposals ADD COLUMN IF NOT EXISTS memory_record text;         -- the change outcome written to research memory

SELECT column_name FROM information_schema.columns
WHERE table_schema = 'usr' AND table_name = 'proposals' AND column_name IN ('applied_value', 'version_table', 'version_id', 'memory_record')
ORDER BY 1;
