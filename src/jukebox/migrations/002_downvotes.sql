-- Votes become +1 (up) or -1 (down); existing votes were all upvotes.
ALTER TABLE votes ADD COLUMN value INTEGER NOT NULL DEFAULT 1 CHECK (value IN (-1, 1));
