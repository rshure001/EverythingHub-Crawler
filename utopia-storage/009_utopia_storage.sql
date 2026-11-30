CREATE SCHEMA IF NOT EXISTS utopia_storage;

CREATE TABLE IF NOT EXISTS utopia_storage.objects (
    bucket text NOT NULL,
    object_key text NOT NULL,
    version bigint NOT NULL,
    sha256 char(64) NOT NULL,
    byte_size bigint NOT NULL CHECK (byte_size >= 0),
    content_type text NOT NULL DEFAULT 'application/octet-stream',
    replica_roots text[] NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    PRIMARY KEY (bucket, object_key, version)
);
CREATE INDEX IF NOT EXISTS utopia_objects_current_idx
    ON utopia_storage.objects(bucket, object_key, version DESC)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS utopia_objects_sha_idx ON utopia_storage.objects(sha256);

CREATE TABLE IF NOT EXISTS utopia_storage.events (
    event_id bigserial PRIMARY KEY,
    bucket text NOT NULL,
    object_key text NOT NULL,
    version bigint NOT NULL,
    action text NOT NULL CHECK (action IN ('PUT','SOFT_DELETE')),
    sha256 char(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS utopia_storage_events_created_idx ON utopia_storage.events(created_at DESC);

ALTER TABLE utopia_storage.objects ENABLE ROW LEVEL SECURITY;
ALTER TABLE utopia_storage.events ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON SCHEMA utopia_storage FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA utopia_storage FROM PUBLIC;
DO $revoke_optional_roles$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL ON SCHEMA utopia_storage FROM anon';
        EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA utopia_storage FROM anon';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON SCHEMA utopia_storage FROM authenticated';
        EXECUTE 'REVOKE ALL ON ALL TABLES IN SCHEMA utopia_storage FROM authenticated';
    END IF;
END
$revoke_optional_roles$;
DROP POLICY IF EXISTS utopia_storage_api_objects ON utopia_storage.objects;
DROP POLICY IF EXISTS utopia_storage_api_events ON utopia_storage.events;
CREATE POLICY utopia_storage_api_objects ON utopia_storage.objects
    FOR ALL TO utopia_storage_api USING (true) WITH CHECK (true);
CREATE POLICY utopia_storage_api_events ON utopia_storage.events
    FOR ALL TO utopia_storage_api USING (true) WITH CHECK (true);
GRANT USAGE ON SCHEMA utopia_storage TO utopia_storage_api;
GRANT SELECT, INSERT, UPDATE ON utopia_storage.objects TO utopia_storage_api;
GRANT SELECT, INSERT ON utopia_storage.events TO utopia_storage_api;
GRANT USAGE, SELECT ON SEQUENCE utopia_storage_events_event_id_seq TO utopia_storage_api;
