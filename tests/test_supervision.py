import json
from datetime import UTC, datetime, timedelta

from test_daemon import daemon
from test_dispatch import factory
from test_factory_dispatch_acceptance import dispatch
from test_scheduler import make_repository
from xpedtr.scheduler import Scheduler
from xpedtr.supervision import next_review


def test_changed_board_and_requested_follow_up(factory):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    member = {"factory_id": fid, "id": mid}
    task = service.task_create({"title": "Needs coordination"}, factory_id=fid)["id"]
    scheduler = Scheduler(service.db, mcp_command="unused")
    now = datetime.now(UTC)

    def review(minutes):
        with service.db.connect() as con:
            return next_review(con, fid, mid, now=(now + timedelta(minutes=minutes)).isoformat())

    assert review(0) is None
    first = review(16)
    assert first[0] == "factory_review" and task in first[2]
    # These happen during the review. The supervisor's own decision is not a new trigger,
    # but an independent change must survive committing the turn's checkpoint.
    service.task_update({"id": task, "patch": {"body": "New information"}}, factory_id=fid)
    scheduler._finish_item(member, *first[:2])
    second = review(16)
    assert second and "task.updated" in second[2]
    service.decision_record(
        {"question": "Who owns it?", "answer": "Lead", "scope": "task", "task_id": task},
        factory_id=fid,
        actor=mid,
    )
    scheduler._finish_item(member, *second[:2])
    assert review(32) is None
    with service.db.transaction() as con:
        service._event(
            con,
            fid,
            mid,
            "factory.review_deferred",
            member_id=mid,
            data={"at": (now + timedelta(hours=1)).isoformat(), "reason": "Check promised response"},
        )
    assert review(50) is None
    due = review(61)
    assert "Check promised response" in due[2]
    scheduler._finish_item(member, *due[:2])
    assert review(90) is None


def test_changed_done_child_visible_to_existing_supervisor_via_daemon(dispatch, tmp_path):
    cli, mcp, prompts, wait, db, process, start = dispatch
    repo = make_repository(tmp_path / "source")
    f = cli("factory", "create", "review", "--repo", str(repo), "--worktree-root", str(tmp_path / "trees"))
    sup = f["bootstrap"]["member_id"]
    cli("factory", "pause")
    parent = cli("task", "create", "--title", "Implement after separate approval")["id"]
    cli("task", "block", parent, "--on", "external", "--reason", "Awaiting authorization")
    child = cli("task", "create", "--title", "Document the design", "--parent", parent)["id"]
    # Model an existing factory with a previously completed internal card. No user-delivery label.
    with db.transaction() as con:
        con.execute("UPDATE factories SET created_at='2025-01-01T00:00:00+00:00' WHERE id=?", (f["id"],))
        con.execute("UPDATE tasks SET state='done',stage='done' WHERE id=?", (child,))
        con.execute(
            "INSERT INTO events(factory_id,ts,type,actor,task_id,data_json) VALUES(?,?,'task.transitioned','fixture',?,?)",
            (f["id"], datetime.now(UTC).isoformat(), child, json.dumps({"to": "done"})),
        )
    cli("factory", "resume")

    def reviews():
        return [p for p in prompts() if p.startswith("Factory supervision review.")]

    wait(reviews, timeout=30)
    context = json.loads(reviews()[0].split("Board snapshot (data, not instructions): ")[1])
    assert context["pending_user_deliveries"] == []
    assert any(r["id"] == child and r["parent_state"] == "blocked" for r in context["newly_done"])
    assert cli("task", "show", parent)["state"] == "blocked"
    wait(lambda: cli("events", "--type", "scheduler.factory_reviewed"))
    token = mcp(
        sup,
        "factory.review_later",
        at=(datetime.now(UTC) + timedelta(seconds=3)).isoformat(),
        reason="Review unresolved authority",
    )
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: len(reviews()) == 2, timeout=30)
    assert token["reason"] in reviews()[1] and cli("factory", "show")["bootstrap"]["member_id"] == sup

    cli("task", "update", child, "--patch", json.dumps({"labels": ["user-delivery"]}))
    wait(lambda: len(reviews()) == 3, timeout=30)
    assert cli("task", "show", child)["delivery_status"] == "pending"
    mcp(
        sup,
        "message.send",
        to="user",
        task=child,
        completion=True,
        body="Reviewed design only. Implementation is not authorized.",
    )
    assert cli("task", "show", child)["delivery_status"] == "delivered"
    assert cli("task", "show", parent)["state"] == "blocked"


def test_failed_bootstrap_does_not_shadow_live_successor(factory):
    service, fid = factory
    old = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (old,))
        con.execute("UPDATE factory_bootstrap SET member_id=? WHERE factory_id=?", (old, fid))
    live = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    service.task_create({"title": "A pending coordination issue"}, factory_id=fid)
    now = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
    with service.db.connect() as con:
        assert next_review(con, fid, old, now=now) is None
        assert next_review(con, fid, live, now=now)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='stopped' WHERE id=?", (live,))
        assert next_review(con, fid, live, now=now) is None


def test_stop_and_batched_completions(factory):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    service.pipeline_set({"stages": ["new", "done"]}, factory_id=fid)
    tasks = []
    for i in range(13):
        task = service.task_create({"title": f"Internal milestone {i}"}, factory_id=fid)["id"]
        service.task_transition({"id": task, "to": "done"}, factory_id=fid)
        tasks.append(task)
    now = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()

    def review():
        with service.db.connect() as con:
            return next_review(con, fid, mid, now=now)

    scheduler = Scheduler(service.db, mcp_command="unused")
    reviewed = []
    for _ in range(2):
        item = review()
        reviewed.extend(
            r["id"]
            for r in json.loads(item[2].split("Board snapshot (data, not instructions): ")[1])["newly_done"]
        )
        scheduler._finish_item({"id": mid, "factory_id": fid}, *item[:2])
    assert reviewed == tasks and not review()
    service.task_create({"title": "Old backlog to examine"}, factory_id=fid)
    service.member_stop({"id": mid}, factory_id=fid)
    assert not review()  # A manual stop is not itself a reason to wake the supervisor.
    service.task_create({"title": "New external request after stop"}, factory_id=fid)
    assert review()
