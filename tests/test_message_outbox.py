"""Message-email outbox tests. Run:  py tests/test_message_outbox.py

No network: Resend, the callbacks marker and the sweep query are stubbed.
Covers the 2026-12-10 fix — a held message email must survive a failed
send and a process restart.
"""
import asyncio
import os
import sys

# Blank the real services BEFORE importing main (dotenv does not override).
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_KEY"] = ""
os.environ["ZEP_API_KEY"] = ""
os.environ["RESEND_API_KEY"] = "test-key"
os.environ["SENTRY_DSN"] = ""
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402

main.MESSAGE_EMAIL_RETRY_DELAYS = (0.01, 0.01)


class Stubs:
    def __init__(self, send_results=None, rows=None):
        self.send_results = list(send_results or [])
        self.sent = []          # every send attempt (kwargs)
        self.marked = []        # callback ids marked sent
        self.rows = rows or []  # what the sweep query returns

    async def send(self, **kw):
        self.sent.append(kw)
        return self.send_results.pop(0) if self.send_results else True

    async def mark(self, callback_id):
        self.marked.append(callback_id)
        return True

    async def unsent(self, **kw):
        return [r for r in self.rows if r["id"] not in self.marked]

    def install(self):
        main.send_specialist_email = self.send
        main.mark_message_emailed = self.mark
        main.list_unsent_messages = self.unsent
        main._pending_messages.clear()
        main._sending_callback_ids.clear()
        return self


def hold(call_id="call_1", callback_id="cb-1", email="kase@example.com"):
    key = main._pending_key(call_id, email)
    main._pending_messages[key] = {
        "specialist_email": email,
        "specialist_name": "Kase",
        "caller_name": "Shane",
        "caller_phone": "+14065550100",
        "versions": ["first wording", "corrected wording"],
        "callback_id": callback_id,
        "timer": None,
    }
    return key


async def test_success_marks_row_sent():
    s = Stubs([True]).install()
    key = hold()
    assert await main._flush_pending_message(key, why="call_ended") is True
    assert len(s.sent) == 1 and s.marked == ["cb-1"]
    assert s.sent[0]["call_summary"].startswith("corrected wording")
    assert "first wording" in s.sent[0]["call_summary"]
    assert not main._pending_messages and not main._sending_callback_ids


async def test_transient_failure_is_retried():
    s = Stubs([False, False, True]).install()
    assert await main._flush_pending_message(hold(), why="call_ended") is True
    assert len(s.sent) == 3 and s.marked == ["cb-1"]


async def test_total_failure_leaves_row_pending_then_sweep_sends_it():
    row = {"id": "cb-1", "specialist_email": "kase@example.com", "specialist_assigned": "Kase",
           "caller_name": "Shane", "caller_phone": "+14065550100", "notes": "corrected wording",
           "created_at": "2026-12-10T00:00:00+00:00"}
    s = Stubs([False, False, False], rows=[row]).install()
    assert await main._flush_pending_message(hold(), why="call_ended") is False
    assert len(s.sent) == 3 and s.marked == []          # the old code stopped here: lost
    assert await main._sweep_unsent_messages() == 1     # Resend is back
    assert s.marked == ["cb-1"]
    assert s.sent[-1]["specialist_email"] == "kase@example.com"
    assert s.sent[-1]["call_summary"] == "corrected wording"
    assert await main._sweep_unsent_messages() == 0     # and it is not sent twice
    assert len(s.sent) == 4


async def test_restart_during_hold_is_recovered_by_sweep():
    # Process died: memory is empty, the row is still "pending".
    row = {"id": "cb-9", "specialist_email": "dillon@example.com", "specialist_assigned": "Dillon store",
           "caller_name": None, "caller_phone": "unknown", "notes": "wants 3 bags of cat food",
           "created_at": "2026-12-10T00:00:00+00:00"}
    s = Stubs(rows=[row]).install()
    assert await main._sweep_unsent_messages() == 1
    assert s.marked == ["cb-9"]
    assert s.sent[0]["caller_name"] == "Unknown caller" and s.sent[0]["caller_phone"] == "unknown"


async def test_sweep_skips_messages_still_held_or_mid_send():
    rows = [{"id": "cb-1", "specialist_email": "a@example.com", "notes": "x", "created_at": "t"},
            {"id": "cb-2", "specialist_email": "b@example.com", "notes": "y", "created_at": "t"}]
    s = Stubs(rows=rows).install()
    hold(callback_id="cb-1")                 # still inside the per-call hold
    main._sending_callback_ids.add("cb-2")   # a flush is sending it right now
    assert await main._sweep_unsent_messages() == 0
    assert s.sent == []


async def test_shutdown_flush_does_not_wait_out_retries():
    s = Stubs([False, True]).install()
    assert await main._flush_pending_message(hold(), why="shutdown") is False
    assert len(s.sent) == 1 and s.marked == []   # left "pending" for the next start's sweep


async def test_repeat_flush_is_a_noop():
    s = Stubs().install()
    key = hold()
    await main._flush_pending_message(key, why="call_ended")
    assert await main._flush_pending_message(key, why="hold timeout") is False
    assert len(s.sent) == 1


async def run():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        try:
            await t()
            print(f"ok   {t.__name__}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"FAIL {t.__name__}: {type(e).__name__}: {e}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if asyncio.run(run()) else 0)
