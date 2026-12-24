import hashlib
import json
from importlib.resources import files

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


@pytest.fixture
def board(tmp_path):
    service = Service(Database(tmp_path / 'factory.db'))
    fid = service.execute('factory.create', {'name': 'demo', 'no_supervisor': True})['id']
    service.execute('policy.set', {'key': 'autonomy', 'value': 'ask'}, factory_id=fid)  # these tests cover blocking questions
    with service.db.transaction() as con:
        for role in ('team-lead', 'supervisor', 'implementer', 'reviewer'):
            con.execute("""INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
                SELECT ?,factory_id,?,id,'idle',?,'now','now' FROM roles WHERE factory_id=? AND name=? AND active=1""",
                        (role, role, hashlib.sha256(role.encode()).hexdigest(), fid, role))
    return service


def test_park_assigned_review_and_restore_only_through_intake(board):
    run, member = board.execute, board.execute_member
    task = run('task.create', {'title': 'artifact', 'acceptance_criteria': ['works']})['id']
    for stage in ('ready', 'plan', 'implement'):
        run('task.transition', {'id': task, 'to': stage})
    run('task.claim', {'id': task, 'member_id': 'implementer'})
    member('implementer', 'evidence.add', {'task_id': task, 'kind': 'artifact', 'ref': 'tree:123', 'summary': 'frozen'})
    member('implementer', 'task.transition', {'id': task, 'to': 'review'})
    run('task.claim', {'id': task, 'member_id': 'reviewer'})
    member('reviewer', 'finding.add', {'task_id': task, 'severity': 'major', 'body': 'issue'})
    member('reviewer', 'task.block', {'id': task, 'on': 'external', 'reason': 'waiting for equipment'})
    defer = {'id': task, 'to': 'backlog', 'note': 'Next quarter'}
    for token in ('implementer', 'reviewer', 'supervisor'):
        with pytest.raises(ServiceError, match='permission denied'):
            member(token, 'task.transition', defer)
    with pytest.raises(ServiceError, match='note'):
        run('task.transition', {'id': task, 'to': 'backlog'})
    parked = member('team-lead', 'task.transition', defer)
    assert parked['state'] == 'backlog' and parked['stage'] == 'new'
    assert parked['assignee_id'] is parked['blocked_on'] is parked['blocked_reason'] is None
    assert run('member.show', {'id': 'reviewer'})['current_task_id'] is None
    assert parked['implementer_id'] == 'implementer' and parked['reopen_count'] == 0
    details = run('task.show', {'id': task})
    assert details['evidence'][0]['ref'] == 'tree:123' and details['findings'][0]['body'] == 'issue'
    for action, args in [('task.claim', {'member_id': 'reviewer'}), ('task.block', {'on': 'user', 'reason': 'why?'}),
                         ('task.unblock', {}), ('task.transition', {'to': 'ready'}), ('task.transition', {'to': 'rejected'})]:
        with pytest.raises(ServiceError):
            run(action, {'id': task, **args})
    for action, args in [('user.ask', {'summary': 'why?', 'why': 'test'}), ('message.send', {'to': 'user', 'body': 'why?'})]:
        with pytest.raises(ServiceError, match='only active'):
            run(action, {'task_id': task, **args})
    assert member('supervisor', 'task.transition', {'id': task, 'to': 'new'})['state'] == 'new'
    assert member('supervisor', 'task.transition', defer)['state'] == 'backlog'
    assert run('task.transition', {'id': task, 'to': 'new'})['implementer_id'] == 'implementer'
    for target in ('blocked', 'waiting_user'):
        with pytest.raises(ServiceError, match='use task.block'):
            run('task.transition', {'id': task, 'to': target})
    with pytest.raises(ServiceError, match='reason'):
        run('task.block', {'id': task, 'on': 'external', 'reason': None})


def test_explicit_defer_is_atomic_and_never_answers_other_questions(board):
    run = board.execute
    task = run('task.create', {'title': 'future'})['id']
    other = run('task.create', {'title': 'unrelated'})['id']
    def ask(tid):
        return board.execute_member('supervisor', 'user.ask', {'task_id': tid, 'summary': 'When?', 'why': 'schedule'})['id']
    one, two, separate = ask(task), ask(task), ask(other)
    run('message.send', {'task_id': task, 'to': 'user', 'body': 'Independent note'})
    with board.db.transaction() as con:
        con.execute("""INSERT INTO inbox_items(id,factory_id,kind,summary,details_json,created_at)
                       SELECT 'permission',factory_id,'permission','Allow?',details_json,created_at FROM inbox_items WHERE id=?""", (one,))
    with pytest.raises(ServiceError, match='open user question'):
        run('task.transition', {'id': task, 'to': 'backlog', 'note': 'later'})
    for invalid in ('true', 1):
        with pytest.raises(ServiceError, match='boolean'):
            run('inbox.answer', {'id': one, 'answer': 'later', 'defer_task': invalid})
    reply = run('inbox.answer', {'id': one, 'answer': 'later', 'defer_task': True})
    assert reply['queued_for'] == 'supervisor'
    assert run('task.show', {'id': task})['state'] == 'backlog'
    with board.db.connect() as con:
        states = {r['id']: (r['status'], r['answer_json']) for r in con.execute('SELECT * FROM inbox_items')}
        assert states[one] == ('answered', '"later"') and states[two] == ('withdrawn', None)
        assert states[separate] == states['permission'] == ('open', None)
        assert con.execute("SELECT status FROM inbox_items WHERE summary='Independent note'").fetchone()[0] == 'open'
        assert con.execute("SELECT COUNT(*) FROM messages WHERE to_member_id='supervisor'").fetchone()[0] == 1
    with pytest.raises(ServiceError, match='already resolved'):
        run('inbox.answer', {'id': two, 'answer': 'yes'})


def test_final_answer_retriages_user_hold_but_not_other_conditions(board):
    run = board.execute
    task = run('task.create', {'title': 'test', 'acceptance_criteria': ['tested']})['id']
    run('task.transition', {'id': task, 'to': 'ready'})
    run('task.claim', {'id': task, 'member_id': 'implementer'})
    def ask(summary):
        return run('user.ask', {'task_id': task, 'summary': summary, 'why': 'clarify'})['id']
    a, b = ask('First?'), ask('Second?')
    assert run('task.show', {'id': task})['state'] == 'waiting_user'
    assert run('inbox.answer', {'id': a, 'answer': 'not yet'})['queued_for'] == 'implementer'
    assert run('task.show', {'id': task})['blocked_reason'] == 'Second?'
    run('inbox.answer', {'id': b, 'answer': 'not sure'})
    triage = run('task.show', {'id': task})
    assert triage['state'] == triage['stage'] == 'new' and triage['assignee_id'] is None
    run('task.block', {'id': task, 'on': 'external', 'reason': 'Hardware on order'})
    run('inbox.answer', {'id': ask('Which revision?'), 'answer': 'A'})
    assert run('task.show', {'id': task})['blocked_reason'] == 'Hardware on order'


def test_version_seven_migration_keeps_task_links_and_inbox_history(tmp_path):
    db = Database(tmp_path / 'v7.db')
    with db.connect() as con:
        con.executescript(files('xpedtr').joinpath('schema.sql').read_text().replace(", 'backlog'", '').replace(", 'withdrawn'", ''))
        con.execute("INSERT INTO schema_migrations VALUES(7,'now')")
        con.execute("INSERT INTO factories VALUES('f','Demo','blue','/tmp','{}','{}',1,'active','now','now')")
        con.execute("INSERT INTO tasks(id,factory_id,title,created_at,updated_at) VALUES('parent','f','P','now','now')")
        con.execute("INSERT INTO tasks(id,factory_id,title,parent_id,created_at,updated_at) VALUES('child','f','C','parent','now','now')")
        con.execute("INSERT INTO task_dependencies VALUES('child','parent')")
        con.execute("INSERT INTO evidence VALUES('proof','f','child',NULL,'artifact','abc','retained','now')")
        con.execute("INSERT INTO inbox_items(id,factory_id,kind,summary,details_json,created_at) VALUES('ask','f','user.ask','scope?',?,'now')", (json.dumps({'task_id': 'child'}),))
        con.execute("INSERT INTO inbox_items(id,factory_id,kind,summary,details_json,created_at) VALUES('dup','f','user.ask','scope?',?,'now')", (json.dumps({'task_id': 'child'}),))
    migrated = Service(db)
    migrated.execute('inbox.answer', {'id': 'ask', 'answer': 'later', 'defer_task': True}, factory_id='f')
    migrated = Service(db)
    task = migrated.execute('task.show', {'id': 'child'}, factory_id='f')
    assert task['state'] == 'backlog' and task['depends_on'] == ['parent'] and task['parent_id'] == 'parent'
    assert task['evidence'][0]['ref'] == 'abc'
    with db.connect() as con:
        assert con.execute('PRAGMA foreign_key_check').fetchall() == []
        assert con.execute("SELECT status FROM inbox_items WHERE id='dup'").fetchone()[0] == 'withdrawn'
        assert con.execute("SELECT sql FROM sqlite_master WHERE name='tasks_factory_stage'").fetchone()


@pytest.mark.parametrize('collision', ['factory', 'installation'])
def test_upgrade_rejects_reserved_legacy_stage_without_reinterpreting_work(tmp_path, collision):
    db = Database(tmp_path / 'legacy.db')
    with db.connect() as con:
        con.executescript(files('xpedtr').joinpath('schema.sql').read_text().replace(", 'backlog'", '').replace(", 'withdrawn'", ''))
        con.execute("INSERT INTO schema_migrations VALUES(7,'now')")
        if collision == 'factory':
            con.execute("INSERT INTO factories VALUES('f','Demo','blue','/tmp','{}','{}',1,'active','now','now')")
            con.execute("INSERT INTO pipeline_stages(id,factory_id,name,position,gates_json) VALUES('b','f','backlog',1,'{}')")
        else:
            con.execute("INSERT INTO installation_settings VALUES('default_stages',?,'now')",
                        (json.dumps(['new', {'name': 'backlog', 'gates': {}}, 'done']),))
    with pytest.raises(RuntimeError, match='previous Xpedtr version'):
        db.initialize()
    assert db.health()['schema_version'] == 7
    with db.connect() as con:
        assert "'backlog'" not in con.execute("SELECT sql FROM sqlite_master WHERE name='tasks'").fetchone()[0]
