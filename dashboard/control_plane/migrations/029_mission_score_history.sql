-- The old viewport columns were running maxima. Preserve them before restoring
-- the reported values from each obligation's own verification round.
ALTER TABLE mission_obligations ADD COLUMN best_desktop_score_pct REAL NOT NULL DEFAULT 0;
ALTER TABLE mission_obligations ADD COLUMN best_mobile_score_pct REAL NOT NULL DEFAULT 0;
ALTER TABLE mission_obligations ADD COLUMN best_parity_score_pct REAL NOT NULL DEFAULT 0;

UPDATE mission_obligations
SET best_desktop_score_pct = desktop_score_pct,
    best_mobile_score_pct = mobile_score_pct,
    best_parity_score_pct = parity_score_pct;

UPDATE mission_obligations AS o
SET desktop_score_pct = i.visual_diff_desktop,
    mobile_score_pct = i.visual_diff_mobile,
    parity_score_pct = CASE o.obligation_key
        WHEN 'ux:mobile_390_pixel_parity' THEN i.visual_diff_mobile
        WHEN 'ux:desktop_1440_pixel_parity' THEN i.visual_diff_desktop
        ELSE o.parity_score_pct END
FROM mission_iterations AS i
WHERE i.mission_id = o.mission_id AND i.iteration_number = o.verified_by_iteration
  AND o.status = 'verified' AND i.status IN ('approved', 'rejected')
  AND (i.visual_diff_desktop > 0 OR i.visual_diff_mobile > 0);

CREATE TRIGGER IF NOT EXISTS mission_score_high_water
AFTER UPDATE OF desktop_score_pct, mobile_score_pct, parity_score_pct ON mission_obligations
WHEN NEW.desktop_score_pct > NEW.best_desktop_score_pct
  OR NEW.mobile_score_pct > NEW.best_mobile_score_pct
  OR NEW.parity_score_pct > NEW.best_parity_score_pct
BEGIN
    UPDATE mission_obligations
       SET best_desktop_score_pct = MAX(best_desktop_score_pct, NEW.desktop_score_pct),
           best_mobile_score_pct = MAX(best_mobile_score_pct, NEW.mobile_score_pct),
           best_parity_score_pct = MAX(best_parity_score_pct, NEW.parity_score_pct)
     WHERE id = NEW.id;
END;
