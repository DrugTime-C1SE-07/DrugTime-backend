-- Catalog sync links DAV medications to active ingredients from free text (raw_active_ingredient).
-- DAV has no per-ingredient strength, and nothing reads these columns, so they become optional;
-- the CHECK (strength_value > 0) still applies when a value is present.
ALTER TABLE medication_active_ingredients
    ALTER COLUMN strength_value DROP NOT NULL,
    ALTER COLUMN strength_unit DROP NOT NULL,
    ALTER COLUMN dosing_unit DROP NOT NULL;
