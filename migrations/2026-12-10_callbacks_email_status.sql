-- Message-email outbox marker for the voice agent (main.py, 2026-12-10).
-- APPLY BEFORE deploying the code that writes email_status: an insert naming
-- a column that does not exist fails, and the callbacks row would be lost.
--
-- Existing rows keep email_status NULL on purpose: NULL means "not tracked",
-- so the sweep never re-sends anything taken before this change.
alter table public.callbacks
  add column if not exists email_status text,
  add column if not exists email_sent_at timestamptz;

create index if not exists callbacks_email_pending_idx
  on public.callbacks (created_at)
  where email_status = 'pending';
