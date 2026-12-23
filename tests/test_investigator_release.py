import json
import os
import plistlib
import sqlite3
import subprocess
import sys
import threading
import zipfile
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from xpedtr import investigator_release as release


def run(cwd, *args):
    return subprocess.check_output(args, cwd=cwd, text=True, stderr=subprocess.PIPE).strip()


def test_binary_candidate_is_not_reviewable(tmp_path):
    def git(*args):
        return run(tmp_path, 'git', *args)

    git('init', '-b', 'main')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'Release Test')
    git('commit', '--allow-empty', '-m', 'base')
    (tmp_path / 'src/xpedtr').mkdir(parents=True)
    (tmp_path / 'src/xpedtr/service.py').write_bytes(b'\x00binary candidate')
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests/test_service.py').write_text('def test_fix(): pass\n')
    git('add', '.')
    git('commit', '-m', 'binary')
    with pytest.raises(RuntimeError, match='Binary repair files'):
        release._candidate(tmp_path, git('rev-parse', 'HEAD'))


@pytest.fixture
def installation(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('XPEDTR_HOME', str(home))
    monkeypatch.setenv('UV_TOOL_DIR', str(tmp_path / 'tools'))
    monkeypatch.setenv('UV_TOOL_BIN_DIR', str(tmp_path / 'bin'))
    source = tmp_path / 'source'
    source.mkdir()
    package = source / 'src/xpedtr'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('')
    (package / 'scheduler.py').write_text('')
    (package / 'transcript.py').write_text('fixed = False\n')
    (package / 'cli.py').write_text('def main(): pass\n')
    (source / 'pyproject.toml').write_text('''[build-system]
requires = ["hatchling>=1.26"]
build-backend = "hatchling.build"
[project]
name = "xpedtr"
version = "0.1.0"
requires-python = ">=3.12"
[project.scripts]
xpedtr = "xpedtr.cli:main"
''')
    (source / 'tests').mkdir()
    (source / 'tests/test_service.py').write_text('def test_factories_keep_tasks_and_roles_isolated(): pass\n')

    def git(*args):
        return run(source, 'git', *args)

    run(source, 'uv', 'lock')
    git('init', '-b', 'main')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'Release Test')
    git('add', '.')
    git('commit', '-m', 'base')
    remote = tmp_path / 'remote.git'
    git('clone', '--bare', str(source), str(remote))
    git('remote', 'add', 'origin', str(remote))
    run(source, 'uv', 'tool', 'install', '--python', sys.executable, str(source))
    python = tmp_path / 'tools/xpedtr/bin/python'
    service = tmp_path / 'service'
    args = [str(python), '-m', 'xpedtr.cli', 'serve']
    if sys.platform == 'darwin':
        service.write_bytes(plistlib.dumps({'ProgramArguments': args, 'EnvironmentVariables': {'XPEDTR_HOME': str(home)}}))
    else:
        service.write_text(f'ExecStart={" ".join(args)}\nEnvironment="XPEDTR_HOME={home}"\n')
    monkeypatch.setattr(release.manager, '_path', lambda: service)
    (home / 'daemon.json').write_text(json.dumps({'pid': 100, 'port': 50505}))
    db = sqlite3.connect(home / 'factory.db')
    db.executescript('''CREATE TABLE installation_settings(key, value_json);
        CREATE TABLE members(id, factory_id, role_id, status); CREATE TABLE factory_repos(path);
        CREATE TABLE inbox_items(id, factory_id, kind, status, details_json);
        CREATE TABLE factories(id, status); CREATE TABLE roles(id, name, source);
        CREATE TABLE events(factory_id, member_id, actor, type, data_json);''')
    db.execute('INSERT INTO installation_settings VALUES(?,?)', ('investigator', json.dumps({'enabled': True, 'source_dir': str(source)})))
    db.commit()
    (package / 'transcript.py').write_text('fixed = True\n')
    (source / 'tests/test_fix.py').write_text('''import subprocess
import sys

from xpedtr.transcript import fixed

def test_fix():
    assert fixed
    subprocess.run([sys.executable, '-I', '-c', 'from xpedtr.transcript import fixed; assert fixed'],
                   check=True)
''')
    git('add', 'src', 'tests')
    git('commit', '-m', 'fix')
    (package / 'scheduler.py').write_text('raise RuntimeError("unrelated dirty user work")\n')
    job = tmp_path / 'job'
    job.mkdir()
    commit = git('rev-parse', 'HEAD')
    worktree = home / 'investigator-worktrees/mem-test/xpedtr'
    git('worktree', 'add', '--detach', str(worktree), commit)
    db.executescript("""INSERT INTO factories VALUES('factory','active');
        INSERT INTO roles VALUES('role','investigator','monitor');
        INSERT INTO members VALUES('mem-test','factory','role','stopped');
        INSERT INTO events VALUES('factory','mem-test','monitor','health.investigation_queued','{"inbox_id":"incident"}');""")
    details = {'investigator_config': {'source_dir': str(source)}, 'investigator_member_id': 'mem-test',
               'repair_review': {'commit': commit, 'approved': True},
               'investigation': 'complete', 'release': {'status': 'scheduled', 'commit': commit, 'result': str(job / 'result.json')}}
    db.execute("INSERT INTO inbox_items VALUES('incident','factory','operator.alert','open',?)", (json.dumps(details),))
    db.commit()
    db.close()
    return source, commit, job, python


@pytest.mark.parametrize('fault', ['', 'start', 'health'])
def test_release_from_tested_commit_or_restore(installation, monkeypatch, fault):
    source, commit, job, python = installation
    calls = []
    healthy = True

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            operation = json.loads(self.rfile.read(int(self.headers['content-length'])))['operation']
            assert self.headers['authorization'] == 'Bearer test-token' and operation == 'installation.show'
            self.send_response(200 if healthy else 500)
            self.end_headers()
            self.wfile.write(b'{}')

    server = HTTPServer(('127.0.0.1', 0), Endpoint)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_port
    runtime = Path(os.environ['XPEDTR_HOME']) / 'daemon.json'
    runtime.write_text(json.dumps({'pid': 100, 'port': port, 'token': 'test-token'}))
    monkeypatch.setattr(release, 'HEALTH_TIMEOUT', 0.4)
    def stop():
        calls.append('stop')
        server.shutdown()
        server.server_close()
        thread.join()

    monkeypatch.setattr(release.manager, 'stop', stop)
    monkeypatch.setattr(release.manager, 'status', lambda: {'running': bool(calls and calls[-1] == 'start')})

    def start():
        nonlocal healthy, server, thread
        assert (runtime.parent / 'ui-port').read_text() == str(port)
        calls.append('start')
        first = calls.count('start') == 1
        if fault == 'start' and first:
            raise RuntimeError('test service would not start')
        server = HTTPServer(('127.0.0.1', port), Endpoint)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        healthy = not (fault == 'health' and first)
        if first:
            with closing(sqlite3.connect(runtime.parent / 'factory.db')) as db, db:
                db.execute("INSERT INTO events VALUES('factory','mem-test','daemon','started','{}')")
                if fault == 'health':
                    db.execute('CREATE TABLE migrated(x)')
        runtime.write_text(json.dumps({'pid': 100 + len(calls), 'port': port, 'token': 'test-token'}))

    monkeypatch.setattr(release.manager, 'start', start)
    try:
        if fault:
            with pytest.raises(RuntimeError, match='prior local release restored'):
                release._release(commit, job, incident='incident')
        else:
            release._release(commit, job, incident='incident')
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert run(source, 'git', 'ls-remote', 'origin', 'refs/heads/main').split()[0] == commit
    assert run(job, python, '-I', '-c', 'from xpedtr.transcript import fixed; print(fixed)') == str(not fault)
    assert 'unrelated dirty' in (source / 'src/xpedtr/scheduler.py').read_text()
    with closing(sqlite3.connect(runtime.parent / 'factory.db')) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='migrated'").fetchone()
        assert bool(db.execute("SELECT 1 FROM events WHERE type='started'").fetchone()) == (not fault)


def test_busy_member_prevents_publication_or_restart(installation, monkeypatch):
    source, commit, job, _ = installation
    with sqlite3.connect(Path(os.environ['XPEDTR_HOME']) / 'factory.db') as db:
        db.execute("INSERT INTO members(status) VALUES('busy')")
    monkeypatch.setattr(release.manager, 'stop', lambda: pytest.fail('must not interrupt busy member'))
    with pytest.raises(RuntimeError, match='active agent work'):
        release._release(commit, job, wait=0, incident='incident')
    assert run(source, 'git', 'ls-remote', 'origin', 'refs/heads/main').split()[0] != commit


def test_refuses_stale_worktree_disabled_investigator_and_unrelated_receipt(installation):
    _, commit, job, _ = installation
    home = Path(os.environ['XPEDTR_HOME'])
    worktree = home / 'investigator-worktrees/mem-test/xpedtr'
    with sqlite3.connect(home / 'factory.db') as db:
        assert release._authorized(db, 'incident', commit, job)[1] == worktree
        with pytest.raises(RuntimeError, match='authorization changed'):
            release._authorized(db, 'incident', commit, job / 'wrong-job')
        db.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.repair_review.commit','other')""")
        with pytest.raises(RuntimeError, match='no independent review approval'):
            release._authorized(db, 'incident', commit, job)
        db.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.repair_review.commit',?)""", (commit,))
        (worktree / 'unexpected').write_text('not committed')
        with pytest.raises(RuntimeError, match='exact clean detached'):
            release._authorized(db, 'incident', commit, job)
        db.execute("UPDATE installation_settings SET value_json=json_set(value_json,'$.enabled',json('false'))")
        with pytest.raises(RuntimeError, match='authorization changed'):
            release._authorized(db, 'incident', commit, job)


def test_validator_allows_regression_but_not_host_access(installation, tmp_path):
    import socket

    source, _, job, python = installation
    repo = job / 'sandbox-input'
    repo.mkdir()
    (repo / 'fixture').write_text('input')
    sentinel = tmp_path / 'outside-validation'
    sentinel.write_text('leave unchanged')
    with socket.socket() as listener, subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(20)']) as child:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        try:
            (repo / 'test_boundary.py').write_text(f'''
import os, signal, socket
from pathlib import Path
import pytest

def test_bounded_validation(tmp_path):
    assert Path('fixture').read_text() == 'input'
    (tmp_path / 'result').write_text('ok')
    with pytest.raises(OSError): Path('fixture').write_text('changed')
    with pytest.raises(OSError): Path({str(sentinel)!r}).read_text()
    with pytest.raises(OSError): Path({str(sentinel)!r}).write_text('changed')
    with pytest.raises(OSError): socket.create_connection(('127.0.0.1', {listener.getsockname()[1]}), 1)
    with pytest.raises(OSError): os.kill({child.pid}, signal.SIGCONT)
''')
            validator = release._Validation(job, python)
            validator.run(repo, '-m', 'pytest', '-p', 'no:cacheprovider', 'test_boundary.py')
        finally:
            child.terminate()
    assert sentinel.read_text() == 'leave unchanged' and (repo / 'fixture').read_text() == 'input'


def test_dependency_change_is_detected(tmp_path):
    def wheel(name, requirement):
        with zipfile.ZipFile(tmp_path / name, 'w') as archive:
            archive.writestr('xpedtr-0.1.0.dist-info/METADATA', f'Name: xpedtr\nRequires-Dist: {requirement}\n')
        return tmp_path / name

    assert release._requirements(wheel('a.whl', 'mcp>=1')) == release._requirements(wheel('b.whl', 'mcp>=1'))
    assert release._requirements(wheel('a.whl', 'mcp>=1')) != release._requirements(wheel('c.whl', 'mcp>=2'))
