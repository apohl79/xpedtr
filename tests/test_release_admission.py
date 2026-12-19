import json
from pathlib import Path
import sys
import time

import pytest

from test_daemon import daemon
from test_scheduler import FIXTURE, make_repository
from xpedtr.db import Database
from xpedtr.investigator_release import _quiet_service
from xpedtr.service import Service
from xpedtr.release_admission import turn_admission


def until(check):
    deadline = time.monotonic() + 10
    while not check():
        if time.monotonic() >= deadline:
            raise AssertionError("Expected daemon state was not observed")
        time.sleep(0.03)


def test_quiet_release_fences_turns_without_blocking_idle_daemon_shutdown(daemon, tmp_path, monkeypatch):
    env, start = daemon
    monkeypatch.setenv("XPEDTR_HOME", env["XPEDTR_HOME"])
    db = Database(Path(env["XPEDTR_HOME"]) / "factory.db")
    service = Service(db)
    service.setup()
    entered, finish = tmp_path / "entered", tmp_path / "finish"
    fixture = tmp_path / "hold_acp.py"
    fixture.write_text(
        FIXTURE.read_text().replace(
            "        pending = message",
            "        if 'admission-hold' in message['params']['prompt'][0]['text']:\n"
            "            import time, pathlib\n"
            f"            pathlib.Path({str(entered)!r}).touch()\n"
            f"            while not pathlib.Path({str(finish)!r}).exists(): time.sleep(0.01)\n"
            "        pending = message",
        )
    )
    with db.transaction() as con:
        con.execute(
            """INSERT INTO harnesses(id,kind,command,args_json,env_allowlist_json,supports_json,
            authority_json,priority,installed,healthy,created_at,updated_at) VALUES
            ('fixture','acp',? ,?,'[]','{"native_resume_verified":true}','{}',0,1,1,'now','now')""",
            (sys.executable, json.dumps([str(fixture)])),
        )
    fid = service.factory_create(
        {
            "name": "test",
            "worktree_root": str(tmp_path / "trees"),
            "repos": [str(make_repository(tmp_path / "product"))],
            "bootstrap_supervisor": False,
        }
    )["id"]
    mid = service.member_spawn({"role": "implementer"}, factory_id=fid)["id"]
    process, _ = start()
    with db.connect() as con:

        def count(sql, args=()):
            return con.execute("SELECT COUNT(*) FROM " + sql, args).fetchone()[0]

        until(
            lambda: (
                count("events WHERE member_id=? AND type='scheduler.prompt_completed'", (mid,))
                and count("members WHERE id=? AND status='idle'", (mid,))
            )
        )
        active = service.message_send({"to": mid, "body": "admission-hold"}, factory_id=fid)["id"]
        until(entered.exists)
        try:
            with turn_admission(db.path.parent, exclusive=True) as admitted:
                assert not admitted
            with (
                pytest.raises(RuntimeError, match="active agent work"),
                _quiet_service(con, lambda _: None, wait=0),
            ):
                pytest.fail("A release interrupted an active turn")
        finally:
            finish.touch()
        until(lambda: count("messages WHERE id=? AND delivered_at IS NOT NULL", (active,)))
        with _quiet_service(con, lambda _: None, wait=5):
            msg = service.message_send({"to": mid, "body": "Check only after release."}, factory_id=fid)["id"]
            other = service.member_spawn({"role": "reviewer"}, factory_id=fid)["id"]
            time.sleep(0.6)  # More than one scheduler poll.
            assert count("messages WHERE id=? AND delivered_at IS NULL", (msg,)) == 1
            assert count("events WHERE member_id=? AND type='member.launch_attempted'", (other,)) == 0
            process.terminate()
            process.communicate(timeout=6)
            assert count("members WHERE id=? AND token_hash IS NULL", (mid,)) == 1
            assert (
                count(
                    "runs WHERE member_id=? AND exit_reason='scheduler_shutdown' AND ended_at IS NOT NULL", (mid,)
                )
                == 1
            )
            assert count("events WHERE member_id=? AND type='member.suspended'", (mid,)) == 1
            start()
            time.sleep(0.4)
            assert count("runs WHERE ended_at IS NULL AND member_id=?", (mid,)) == 0
        until(lambda: count("messages WHERE id=? AND delivered_at IS NOT NULL", (msg,)))
        until(lambda: count("events WHERE member_id=? AND type='member.started'", (other,)))
