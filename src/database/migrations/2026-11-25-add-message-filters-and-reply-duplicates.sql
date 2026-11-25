-- Additive defaults preserve existing rules and replies. Safe to apply again.
ALTER TABLE pattern ADD COLUMN IF NOT EXISTS exact_match BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE pattern ADD COLUMN IF NOT EXISTS message_type TEXT NOT NULL DEFAULT 'both';
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'pattern'::regclass AND conname = 'chk_pattern_message_type'
    ) THEN
        ALTER TABLE pattern ADD CONSTRAINT chk_pattern_message_type
            CHECK (message_type IN ('both', 'normal', 'subscription'));
    END IF;
END $$;
ALTER TABLE reply ADD COLUMN IF NOT EXISTS bypass_duplicates BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE adapter_event_action ADD COLUMN IF NOT EXISTS bypass_duplicates BOOLEAN NOT NULL DEFAULT FALSE;
