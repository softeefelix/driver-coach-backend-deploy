-- Voice-coach checklist runs. Additive only.
-- Run with search_path set to the service's DRIVER_COACH_SCHEMA
-- (driver_coach in production, driver_coach_test for a pilot).
-- No CREATE SCHEMA, GRANT, role changes, or writes to public.
-- client_run_id is the offline-queue idempotency key. A repeat insert
-- conflicts and the application returns the original row.
-- items is a JSON array of {id, state, at, via}. state is
-- done|skipped|auto|unconfirmed. via is voice|tap|auto.
DO $$
BEGIN
    IF current_schema() IS NULL OR current_schema() = 'public' THEN
        RAISE EXCEPTION 'a named Driver Coach schema is required';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS checklist_run (
    id uuid PRIMARY KEY,
    client_run_id text NOT NULL,
    session_id uuid NOT NULL,
    truck_no integer NOT NULL,
    driver_id text,
    pacific_day date NOT NULL,
    kind text NOT NULL,
    started_at timestamptz NOT NULL,
    completed_at timestamptz,
    status text NOT NULL,
    items jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT checklist_run_client_run_id_key UNIQUE (client_run_id),
    CONSTRAINT checklist_run_kind_chk CHECK (kind IN (
        'start_of_shift', 'end_of_shift'
    )),
    CONSTRAINT checklist_run_status_chk CHECK (status IN ('completed', 'partial', 'abandoned')),
    CONSTRAINT checklist_run_items_array CHECK (jsonb_typeof(items) = 'array')
);

CREATE INDEX IF NOT EXISTS checklist_run_truck_day
    ON checklist_run (pacific_day, truck_no, started_at);
