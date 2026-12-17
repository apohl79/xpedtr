import json

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


def test_factory_conversation_history_is_scoped_and_actionable(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory, other = (
        service.execute("factory.create", {"name": name, "no_supervisor": True})["id"]
        for name in ("one", "two")
    )

    def run(op, data=None, **extra):
        return service.execute(op, data or {}, factory_id=factory, **extra)

    with service.db.transaction() as c:
        for name, role in [
            ("mem_chief", "supervisor"),
            ("mem_lead", "team-lead"),
            ("mem_worker", "implementer"),
        ]:
            c.execute(
                """INSERT INTO members(id,factory_id,role_id,handle,status,created_at,updated_at)
                SELECT ?,factory_id,id,?,'idle','now','now' FROM roles WHERE factory_id=? AND name=? AND active=1""",
                (name, name[4:], factory, role),
            )
    assert run("conversation.list")["threads"][0]["can_compose"]
    run(
        "message.send",
        {"to": "mem_lead", "body": "Please review this"},
        member_id="mem_chief",
    )
    run("message.send", {"to": "mem_chief", "body": "Reviewed"}, member_id="mem_lead")
    run(
        "message.send",
        {"to": "mem_worker", "body": "Implement the patch"},
        member_id="mem_lead",
    )
    ask = run(
        "user.ask",
        {"summary": "Proceed?", "why": "Ready", "options": ["Yes", "Defer"]},
        member_id="mem_chief",
    )
    second = run(
        "user.ask",
        {"summary": "Another question?", "why": "Unrelated"},
        member_id="mem_chief",
    )
    run("inbox.answer", {"id": ask["id"], "choice": "Defer"})
    msg = run(
        "message.send",
        {"to": "user", "body": "A full announcement", "summary": "Update"},
        member_id="mem_chief",
    )
    run("message.send", {"to": "mem_chief", "body": "New operator instruction"})
    desc = run("conversation.list")["threads"]
    assert len(desc) == 5
    assert sum(bool(t.get("can_compose")) for t in desc) == 3
    history = run("conversation.list", {"thread_id": "pair:supervisor:you"})["entries"]
    assert len(history) == 5
    assert [(r["reply_to"], r["body"]) for r in history if r["kind"] == "answer"] == [
        ("Proceed?", "Defer")
    ]
    notice = next(r for r in history if "A full announcement" in r["body"])
    assert notice["status"] == "open" and notice["inbox_id"] != msg["id"]
    assert (
        len(
            run("conversation.list", {"thread_id": "pair:mem_lead:supervisor"})[
                "entries"
            ]
        )
        == 2
    )
    with service.db.transaction() as c:
        service._event(c, factory, "user", "member.attached", member_id="mem_chief")
    assert not next(
        t for t in run("conversation.list")["threads"] if t["title"] == "Supervisor"
    )["can_compose"]
    with service.db.transaction() as c:
        c.execute("""INSERT INTO members(id,factory_id,role_id,handle,status,created_at,updated_at)
            SELECT 'mem_managed',factory_id,role_id,'managed','idle','now','now' FROM members WHERE id='mem_chief'""")
    assert [
        t["member_id"]
        for t in run("conversation.list")["threads"]
        if t["title"] == "Supervisor"
    ] == ["mem_managed"]
    run("inbox.answer", {"id": second["id"], "answer": "After handover"})
    timeline = run("conversation.list", {"thread_id": "pair:supervisor:you"})["entries"]
    assert [r["body"] for r in timeline if "After handover" in r["body"]] == ["After handover"]
    assert service.execute("conversation.list", {}, factory_id=other)["threads"] == []
    assert (
        service.execute(
            "conversation.list", {"thread_id": "pair:supervisor:you"}, factory_id=other
        )["entries"]
        == []
    )
    with pytest.raises(ServiceError):
        service.execute_member("invalid", "conversation.list", {})


def test_harness_pages_do_not_mix_sessions_or_factories(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory, other = (
        service.execute("factory.create", {"name": name, "no_supervisor": True})["id"]
        for name in ("one", "two")
    )
    with service.db.transaction() as c:
        for f, m in [(factory, "mem_a"), (other, "mem_b")]:
            c.execute(
                """INSERT INTO members(id,factory_id,role_id,handle,status,created_at,updated_at)
                SELECT ?,factory_id,id,'boss','idle','today','today' FROM roles WHERE factory_id=? AND active=1 AND name='supervisor' """,
                (m, f),
            )
            c.executemany(
                "INSERT INTO acp_messages(factory_id,member_id,session_id,speaker,text,message_key,created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    (f, m, "same:session", "agent", f"{m}:{i}", str(i), "simultaneous")
                    for i in range(65)
                ),
            )

    def read(f, **args):
        return service.execute("conversation.list", args, factory_id=f)

    with service.db.transaction() as c:
        c.execute("""INSERT INTO members(id,factory_id,role_id,handle,status,native_session_ref,created_at,updated_at)
            SELECT 'mem_retired',factory_id,role_id,'retired','stopped','same:session','earlier','earlier'
            FROM members WHERE id='mem_a'""")
        c.execute("""INSERT INTO acp_messages(factory_id,member_id,session_id,speaker,text,message_key,created_at)
            SELECT factory_id,'mem_retired',session_id,speaker,text,message_key,'later'
            FROM acp_messages WHERE member_id='mem_a' AND message_key='0'""")
    [direct] = read(factory)["threads"]
    assert (direct["title"], direct["count"], direct["member_id"]) == (
        "Supervisor",
        65,
        "mem_a",
    )
    thread = direct["id"]
    latest = read(factory, thread_id=thread)
    older = read(factory, thread_id=thread, before=latest["next_before"])
    assert older["next_before"] is None
    assert [r["body"] for r in older["entries"] + latest["entries"]] == [
        f"mem_a:{i}" for i in range(65)
    ]
    assert all(
        r["body"].startswith("mem_b:") for r in read(other, thread_id=thread)["entries"]
    )
    with pytest.raises(ValueError):
        read(factory, thread_id=thread, before=json.dumps([1, 2]))
