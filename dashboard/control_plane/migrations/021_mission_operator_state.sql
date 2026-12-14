-- A worker can finish after the operator pauses a mission. Keep its checkpoint,
-- but do not let the scheduler see a runnable mission. Explicit resume/reopen
-- clears paused_at and resets the stall counter. A failed fast gate increments
-- that counter even on older workers that also clear paused_at.
CREATE TRIGGER IF NOT EXISTS mission_preserve_pause
AFTER UPDATE OF status ON missions
WHEN OLD.status = 'paused'
 AND NEW.status IN ('preflight', 'org_provisioning', 'running', 'consensus_review')
 AND (NEW.paused_at IS NOT NULL OR NEW.no_progress_streak > OLD.no_progress_streak)
BEGIN
    UPDATE missions SET status = 'paused', paused_at = OLD.paused_at WHERE id = NEW.id;
END;

-- Only explicit feedback reopening clears the terminal timestamp.
CREATE TRIGGER IF NOT EXISTS mission_preserve_cancellation
BEFORE UPDATE OF status ON missions
WHEN OLD.status = 'cancelled' AND NEW.status <> 'cancelled' AND NEW.completed_at IS NOT NULL
BEGIN
    SELECT RAISE(IGNORE);
END;
