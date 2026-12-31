BEGIN;
-- NULL marks a historical run. Only newly queued runs can bind on first start.
ALTER TABLE acquisitions ADD COLUMN source_identity jsonb;
ALTER TABLE acquisitions ALTER COLUMN source_identity SET DEFAULT '{}'::jsonb;
ALTER TABLE acquisitions ADD COLUMN source_blocked boolean NOT NULL DEFAULT false;
ALTER TABLE acquisitions ADD CHECK (NOT source_blocked OR status='failed');
ALTER TABLE acquisition_files ADD COLUMN inventory_observed_at timestamptz;

CREATE FUNCTION protect_acquisition_source() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF ((OLD.source_identity IS DISTINCT FROM '{}'::jsonb OR NEW.source_identity IS NULL)
       AND NEW.source_identity IS DISTINCT FROM OLD.source_identity)
       OR (OLD.source_identity IS DISTINCT FROM '{}'::jsonb AND
           (NEW.account_identity,NEW.case_id,NEW.account_id,NEW.category,NEW.scope_path)
           IS DISTINCT FROM (OLD.account_identity,OLD.case_id,OLD.account_id,OLD.category,OLD.scope_path))
       OR (OLD.source_blocked AND (NOT NEW.source_blocked
           OR NEW.status IN ('queued','running','pausing','completed'))) THEN
        RAISE EXCEPTION 'Acquisition source binding cannot be replaced' USING ERRCODE = '23514';
    END IF;
    IF NEW.status='completed' AND OLD.status IS DISTINCT FROM NEW.status AND
       (NEW.source_identity IS NULL OR NEW.source_identity='{}'::jsonb
        OR NOT NEW.inventory_complete OR NEW.limitations<>'[]'::jsonb OR EXISTS (
            SELECT 1 FROM acquisition_inventory_gaps g
            LEFT JOIN acquisition_inventory_resolutions r ON r.gap_id=g.id
            WHERE g.acquisition_id=NEW.id AND r.gap_id IS NULL
        )) THEN
        RAISE EXCEPTION 'Acquisition has no confirmed source or has unresolved inventory' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER protect_acquisition_source
BEFORE UPDATE ON acquisitions FOR EACH ROW EXECUTE FUNCTION protect_acquisition_source();

CREATE TABLE acquisition_inventory_gaps (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    acquisition_id uuid NOT NULL REFERENCES acquisitions(id),
    category text NOT NULL,
    area text NOT NULL,
    object_id text,
    code text NOT NULL,
    detail text NOT NULL,
    discovered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE NULLS NOT DISTINCT (acquisition_id,category,area,object_id,code)
);

CREATE TABLE acquisition_inventory_resolutions (
    gap_id bigint PRIMARY KEY REFERENCES acquisition_inventory_gaps(id),
    file_id bigint NOT NULL REFERENCES acquisition_files(id),
    sha256 char(64) NOT NULL,
    resolved_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE FUNCTION require_open_acquisition_inventory() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1 FROM acquisitions
    WHERE id=NEW.acquisition_id AND status IN ('running','pausing')
          AND source_identity IS NOT NULL AND source_identity<>'{}'::jsonb
    FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Inventory finding requires an active bound acquisition' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER require_open_acquisition_inventory
BEFORE INSERT ON acquisition_inventory_gaps FOR EACH ROW EXECUTE FUNCTION require_open_acquisition_inventory();

CREATE FUNCTION require_verified_inventory_resolution() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM 1
    FROM acquisition_inventory_gaps g
    JOIN acquisition_files f ON f.id=NEW.file_id AND f.acquisition_id=g.acquisition_id
    JOIN acquisitions a ON a.id=g.acquisition_id
    WHERE g.id=NEW.gap_id AND g.code='unsupported_object'
      AND a.status='running' AND a.inventory_complete
      AND g.object_id=f.source_id AND g.category=a.category
      AND f.metadata->>'_fca_inventory_area'=g.area
      AND f.inventory_observed_at>g.discovered_at
      AND f.status='completed' AND f.sha256=NEW.sha256
    FOR UPDATE OF a;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Resolution requires a later verified file from the same source and area' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER require_verified_inventory_resolution
BEFORE INSERT ON acquisition_inventory_resolutions FOR EACH ROW EXECUTE FUNCTION require_verified_inventory_resolution();

GRANT SELECT, INSERT ON acquisition_inventory_gaps, acquisition_inventory_resolutions TO fca_api;
GRANT USAGE ON SEQUENCE acquisition_inventory_gaps_id_seq TO fca_api;
INSERT INTO schema_migrations(version,name) VALUES(10,'acquisition_provenance');
COMMIT;
