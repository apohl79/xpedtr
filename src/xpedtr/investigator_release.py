"""Publish one tested investigator fix and replace this host's installed Xpedtr package."""

from __future__ import annotations

import argparse
import fcntl
import json
import plistlib
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

from . import service_manager as manager
from .release_admission import turn_admission
from .client import Client
from .daemon import _bind, home_path
from .investigator import is_source_available


def _run(*args, cwd=None, env=None, timeout=300, strip=True, label=None):
    result = subprocess.run(args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=timeout)
    if result.returncode:
        print(result.stdout[-2000:], result.stderr[-2000:], file=sys.stderr, flush=True)
        label = label or f'{Path(args[0]).name} {args[1]}'
        raise RuntimeError(f'{label} failed (exit {result.returncode}); see release log')
    return result.stdout.strip() if strip else result.stdout


def _config(db):
    row = db.execute("SELECT value_json FROM installation_settings WHERE key='investigator'").fetchone()
    settings = json.loads(row[0]) if row else {}
    if settings.get('enabled') is not True or not is_source_available(settings.get('source_dir', '')):
        raise RuntimeError('Investigator disabled or Xpedtr sources unavailable')
    source = Path(settings['source_dir']).resolve()
    if any(Path(path).resolve() == source for (path,) in db.execute('SELECT path FROM factory_repos')):
        raise RuntimeError('Investigator release cannot target a factory repository')
    return source


def _authorized(db, incident, commit, job=None, *, require_review=True):
    row = db.execute("""SELECT m.id, i.details_json, s.value_json FROM inbox_items i
        JOIN factories f ON i.factory_id=f.id JOIN members m ON m.factory_id=f.id
            AND m.id=json_extract(i.details_json,'$.investigator_member_id')
        JOIN roles r ON r.id=m.role_id AND r.name='investigator' AND r.source='monitor'
        JOIN installation_settings s ON s.key='investigator'
        WHERE i.id=? AND i.kind='operator.alert' AND i.status='open' AND f.status='active'
        AND EXISTS(SELECT 1 FROM events e WHERE e.factory_id=f.id AND e.member_id=m.id AND e.actor='monitor'
            AND e.type='health.investigation_queued' AND json_extract(e.data_json,'$.inbox_id')=i.id)""", (incident,)).fetchone()
    if not row:
        raise RuntimeError('No open managed investigator incident')
    member, details, settings = row[0], json.loads(row[1]), json.loads(row[2])
    receipt = details.get('release') or {}
    if (settings.pop('enabled', False) is not True or settings != details.get('investigator_config')
            or details.get('investigation') not in ({'running', 'complete'} if job else {'running'})
            or (job and receipt != {'status': 'scheduled', 'commit': commit, 'result': str(job / 'result.json')})
            or (not job and receipt)):
        raise RuntimeError('Investigation or release authorization changed')
    if require_review and details.get('repair_review') != {'commit': commit, 'approved': True}:
        raise RuntimeError('Exact fix commit has no independent review approval')
    source = _config(db)
    worktree = home_path().resolve() / 'investigator-worktrees' / member / 'xpedtr'
    listing = _run('git', '-C', source, 'worktree', 'list', '--porcelain', '-z')
    record = f'worktree {worktree}\0HEAD {commit}\0detached'
    if (worktree.resolve() != worktree or record not in listing.split('\0\0')
            or _run('git', '-C', worktree, 'status', '--porcelain', '--untracked-files=all')):
        raise RuntimeError('Expected the exact clean detached investigator fix worktree')
    return source, worktree


def _target():
    python = Path(_run('uv', 'tool', 'dir')) / 'xpedtr/bin/python'
    service = manager._path()
    if sys.platform == 'darwin':
        config = plistlib.loads(service.read_bytes())
        args, home = config['ProgramArguments'], config['EnvironmentVariables']['XPEDTR_HOME']
    else:
        fields = dict(line.split('=', 1) for line in service.read_text().splitlines() if '=' in line)
        args = shlex.split(fields['ExecStart'])
        home = shlex.split(fields['Environment'])[0].removeprefix('XPEDTR_HOME=')
    if args != [str(python), '-m', 'xpedtr.cli', 'serve'] or Path(home).resolve() != home_path().resolve():
        raise RuntimeError('Not the configured Xpedtr uv tool service')
    return python


class _Validation:
    """Only trusted tools/dependencies are prepared outside the OS test sandbox."""

    def __init__(self, root, python):
        self.root = root.resolve()
        if sys.platform == 'darwin' and Path('/usr/bin/sandbox-exec').exists():
            self.sandbox = 'seatbelt'
        elif sys.platform == 'linux' and Path('/usr/bin/bwrap').exists():
            self.sandbox = 'bubblewrap'
        else:
            raise RuntimeError('No supported release validation sandbox; operator review required')
        self.venv = self.root / 'validator'
        _run('uv', 'venv', '--python', str(python), str(self.venv), cwd=self.root)
        self.python = self.venv / 'bin/python'
        # Resolve trusted installed versions into the throwaway venv. Never mount live site-packages.
        installed = json.loads(_run(python, '-I', '-c',
            'import importlib.metadata as m,json; print(json.dumps([d.metadata["Name"]+"=="+d.version '
            'for d in m.distributions() if d.metadata["Name"].lower()!="xpedtr"]))'))
        _run('uv', 'pip', 'install', '--python', str(self.python), 'hatchling>=1.26', 'pytest', 'pip', *installed,
             cwd=self.root)
        bases = json.loads(_run(self.python, '-I', '-c', 'import json,sys; print(json.dumps([sys.base_prefix, sys.base_exec_prefix]))'))
        self.runtime = [self.venv, *(Path(p) for p in bases), self.python.resolve()]

    def test_wheel(self, repo, wheel, tests):
        self.run(repo, '-m', 'pip', '--isolated', 'install', '--no-index', '--no-deps', str(wheel),
                 inputs=(wheel.parent,), output=self.venv)
        self.run(repo, '-m', 'pytest', '-p', 'no:cacheprovider', '-o', 'pythonpath=', *tests)

    def run(self, repo, *args, inputs=(), output=None):
        with tempfile.TemporaryDirectory(dir=self.root, prefix='sandbox-') as name:
            scratch = Path(name).resolve()
            writable = [scratch] + ([output.resolve()] if output else [])
            env = {'HOME': str(scratch), 'TMPDIR': str(scratch), 'XPEDTR_HOME': str(scratch / 'xpedtr-home'),
                   'PATH': f'{self.python.parent}:/usr/bin:/bin', 'LC_ALL': 'C', 'TZ': 'UTC',
                   'PYTHONDONTWRITEBYTECODE': '1', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'GIT_TERMINAL_PROMPT': '0'}
            read = [p for p in dict.fromkeys([repo.resolve(), *self.runtime, *inputs]) if p not in writable]
            if self.sandbox == 'seatbelt':
                read += [Path(p) for p in ('/System/Library', '/usr/lib', '/usr/bin', '/bin', '/usr/share/zoneinfo')]
                # Params keep paths as data rather than interpolating them into the profile.
                defines = []
                rules = ['(version 1)', '(deny default)', '(import "dyld-support.sb")', '(allow process-exec*)',
                         '(allow file-read* (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom"))',
                         '(allow file-write-data (literal "/dev/null"))']
                for i, path in enumerate(dict.fromkeys([*read, *writable])):
                    defines += ['-D', f'P{i}={path}']
                    access = 'file-read* file-write*' if path in writable else 'file-read* file-map-executable'
                    rules.append(f'(allow {access} (subpath (param "P{i}")))')
                for i, path in enumerate(sorted({a for p in [*read, *writable] for a in p.parents})):
                    defines += ['-D', f'A{i}={path}']
                    rules.append(f'(allow file-read-metadata (literal (param "A{i}")))')
                command = ['/usr/bin/sandbox-exec', *defines, '-p', '\n'.join(rules)]
            else:
                command = ['/usr/bin/bwrap', '--unshare-all', '--die-with-parent', '--new-session',
                           '--cap-drop', 'ALL', '--dev', '/dev', '--proc', '/proc']
                for directory in ['/usr', '/bin', '/lib', '/lib64']:
                    if Path(directory).exists():
                        command += ['--ro-bind', directory, directory]
                for path in read:
                    command += ['--ro-bind', str(path), str(path)]
                for path in writable:
                    command += ['--bind', str(path), str(path)]
                command += ['--remount-ro', '/', '--chdir', str(repo), '--']
            _run(*command, self.python, '-I', *args, cwd=repo, env=env, timeout=900,
                 label=f'Sandboxed {args[1]}')


def _wheel(repo, revision, dest, validator):
    _run('git', 'checkout', '--quiet', '--detach', revision, cwd=repo)
    dest.mkdir()
    validator.run(repo, '-m', 'hatchling', 'build', '-t', 'wheel', '-d', str(dest), output=dest)
    wheel, = dest.glob('xpedtr-*.whl')
    return wheel


def _requirements(wheel):
    with zipfile.ZipFile(wheel) as archive:
        metadata, = (n for n in archive.namelist() if n.endswith('.dist-info/METADATA'))
        return sorted(line for line in archive.read(metadata).decode().splitlines()
                      if line.startswith(('Requires-Dist:', 'Requires-Python:')))


def _verify_install(python, wheel):
    package = Path(_run(python, '-I', '-c', 'import xpedtr; print(xpedtr.__path__[0])'))
    if not package.resolve().is_relative_to(python.parent.parent.resolve()):
        raise RuntimeError('Expected a non-editable installed Xpedtr package')
    actual = {p.relative_to(package).as_posix() for p in package.rglob('*')
              if p.is_file() and '__pycache__' not in p.parts}
    with zipfile.ZipFile(wheel) as archive:
        expected = {p[7:] for p in archive.namelist() if p.startswith('xpedtr/') and not p.endswith('/')}
        if actual != expected or any((package / p).read_bytes() != archive.read('xpedtr/' + p) for p in actual):
            raise RuntimeError('Installed Xpedtr does not match the expected release')


HEALTH_TIMEOUT = 30


def _start_on_port(port):
    home = home_path()
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while True:
        try:
            _bind('127.0.0.1', home, port).close()
            break
        except RuntimeError:
            if time.monotonic() >= deadline:
                raise
    (home / 'ui-port').write_text(str(port))
    manager.start()


def _healthy(old_pid, port):
    deadline = time.monotonic() + HEALTH_TIMEOUT
    while time.monotonic() < deadline:
        try:
            runtime = json.loads((home_path() / 'daemon.json').read_text())
            if runtime['pid'] != old_pid and runtime['port'] == port and Client().execute('installation.show', {}) is not None:
                return
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(0.25)
    raise RuntimeError('Replacement daemon did not answer on the original port')


def _connection():
    return sqlite3.connect((home_path() / 'factory.db').resolve().as_uri() + '?mode=rw', uri=True, timeout=10)


# The review and release that admit a repair run from the installed package, so a repair cannot replace
# them in its own release. A change to them would bind every later repair, so it needs the operator.
_RELEASE_GATE_PATHS = {
    'src/xpedtr/investigator.py', 'src/xpedtr/investigation_turn.py',
    'src/xpedtr/investigator_release.py', 'src/xpedtr/release_admission.py',
}


def _repair_paths(names):
    tests = [p for p in names if re.fullmatch(r'tests/test_[\w]+\.py', p)]
    if _RELEASE_GATE_PATHS.intersection(names):
        raise RuntimeError('Changes to the review or release gate require operator review')
    if not tests and any(p.startswith('src/xpedtr/') for p in names):
        raise RuntimeError('A package fix requires a focused regression test')
    return tests


def _candidate(source, commit):
    def git(*args):
        return _run('git', '-C', source, *args)

    parents = git('rev-list', '--parents', '-1', commit).split()
    if len(parents) != 2 or parents[0] != commit:
        raise RuntimeError('Expected one non-merge fix commit')
    base = parents[1]
    names = git('diff', '--name-only', '--no-renames', base, commit).splitlines()
    tests = _repair_paths(names)
    modes = git('ls-tree', '-r', commit, '--', *names).splitlines()
    if len(modes) != len(names) or any(not line.startswith('100644 blob ') for line in modes):
        raise RuntimeError('Deleted, non-regular or executable repair files require operator review')
    stats = git('diff', '--numstat', '--no-ext-diff', '--no-textconv', '--no-renames', base, commit)
    if any(line.startswith('-\t-\t') for line in stats.splitlines()):
        raise RuntimeError('Binary repair files require operator review')
    return base, tests


def review_diff(db, incident, commit):
    source, _ = _authorized(db, incident, commit, require_review=False)
    base, _ = _candidate(source, commit)
    return _run('git', '-C', source, 'diff', '--no-color', '--no-ext-diff', '--no-textconv',
                '--no-renames', base, commit, strip=False)


@contextmanager
def _quiet_service(db, authorize, wait):
    deadline = time.monotonic() + wait
    while True:
        with turn_admission(home_path(), exclusive=True) as fenced:
            if fenced:
                authorize(db)
                if not db.execute("SELECT 1 FROM members WHERE status IN ('busy','starting') LIMIT 1").fetchone():
                    yield
                    return
        if time.monotonic() >= deadline:
            raise RuntimeError('Service has active agent work; release deferred')
        time.sleep(1)


def _release(commit, job, *, wait=300, incident=None):
    if not re.fullmatch('[a-f0-9]{40}|[a-f0-9]{64}', commit):
        raise ValueError('Expected a full Git commit ID')
    python = _target()
    with closing(_connection()) as db:
        source, _ = _authorized(db, incident, commit, job)

    def git(*args):
        return _run('git', '-C', source, *args)

    base, tests = _candidate(source, commit)
    remote = git('remote', 'get-url', 'origin')
    if git('remote', 'get-url', '--push', 'origin') != remote:
        raise RuntimeError('origin has a separate push target')

    def remote_main():
        return git('ls-remote', '--exit-code', remote, 'refs/heads/main').split()[0]

    if remote_main() not in (base, commit):
        raise RuntimeError('Fix must be one commit directly on published origin/main')

    with tempfile.TemporaryDirectory(prefix='build-', dir=job) as tmp:
        root = Path(tmp)
        repo = root / 'source'
        _run('git', 'clone', '--no-local', '--no-checkout', str(source), str(repo))
        # A repair commit may only exist in a linked worktree's detached HEAD.
        _run('git', 'fetch', str(source), commit, cwd=repo)
        validator = _Validation(root, python)
        old = _wheel(repo, base, root / 'old', validator)
        _verify_install(python, old)
        new = _wheel(repo, commit, root / 'new', validator)
        # Validation and installation reuse the installed dependencies, so a changed requirement would not apply.
        if _requirements(old) != _requirements(new):
            raise RuntimeError('Dependency changes require operator review')
        # Test imports and collection are candidate code too. The wheel and Git source stay read-only.
        validator.test_wheel(repo, new, sorted(set(tests + ['tests/test_service.py::test_factories_keep_tasks_and_roles_isolated'])))

        def authorize(db):
            if _authorized(db, incident, commit, job)[0] != source:
                raise RuntimeError('Investigator source changed')

        with closing(_connection()) as db, closing(sqlite3.connect(root / 'factory.db')) as snapshot:
            with _quiet_service(db, authorize, wait):
                if remote_main() == base:
                    git('push', '--no-follow-tags', 'origin', f'{commit}:refs/heads/main')
                if remote_main() != commit:
                    raise RuntimeError('Published origin/main does not match the tested fix')
            with _quiet_service(db, authorize, wait):
                runtime = json.loads((home_path() / 'daemon.json').read_text())
                schema, saved = 'PRAGMA schema_version', False
                try:
                    manager.stop()
                    db.backup(snapshot)
                    saved = True
                    _run('uv', 'pip', 'install', '--no-deps', '--reinstall', '--python', str(python), str(new))
                    _verify_install(python, new)
                    _start_on_port(runtime['port'])
                    _healthy(runtime['pid'], runtime['port'])
                except Exception as error:
                    if manager.status()['running']:
                        manager.stop()
                    # The prior package cannot run on a database the failed release migrated.
                    if saved and db.execute(schema).fetchone() != snapshot.execute(schema).fetchone():
                        snapshot.backup(db)
                    _run('uv', 'pip', 'install', '--no-deps', '--reinstall', '--python', str(python), str(old))
                    _verify_install(python, old)
                    _start_on_port(runtime['port'])
                    _healthy(runtime['pid'], runtime['port'])
                    raise RuntimeError(f'{error}; prior local release restored (published commit unchanged)') from error


def _record(job, payload, incident):
    with closing(_connection()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        if payload['status'] == 'scheduled':
            if _authorized(db, incident, payload['commit'])[1] != Path.cwd():
                raise RuntimeError('Expected the investigator worktree as current directory')
        else:
            row = db.execute("SELECT details_json FROM inbox_items WHERE id=? AND kind='operator.alert'", (incident,)).fetchone()
            expected = {'status': 'scheduled', 'commit': payload['commit'], 'result': str(job / 'result.json')}
            if not row or json.loads(row[0]).get('release') != expected:
                raise RuntimeError('No matching pending release receipt')
        db.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.release',json(?))
                      WHERE id=? AND kind='operator.alert'""", (json.dumps(payload), incident))
        tmp = job / 'result.tmp'
        tmp.write_text(json.dumps(payload) + '\n')
        tmp.replace(job / 'result.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--incident', required=True)
    parser.add_argument('--worker', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not re.fullmatch('[a-f0-9]{40}|[a-f0-9]{64}', args.commit):
        parser.error('expected a full fix commit SHA')
    jobs = home_path().resolve() / 'investigator-releases'
    jobs.mkdir(exist_ok=True, mode=0o700)
    job = Path(args.worker) if args.worker else Path(tempfile.mkdtemp(prefix='release-', dir=jobs))
    if job.resolve() != job or job.parent != jobs or not re.fullmatch(r'release-[a-zA-Z0-9_]+', job.name):
        parser.error('invalid release job')
    label = 'com.xpedtr.' + job.name
    result = {'commit': args.commit, 'result': str(job / 'result.json')}
    if args.worker:
        try:
            with (jobs / 'lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    _release(args.commit, job, incident=args.incident)
                    result['status'] = 'deployed'
                except Exception as exc:
                    result.update(status='failed', reason=str(exc))
                _record(job, result, args.incident)
        finally:
            if sys.platform == 'darwin':
                subprocess.run(['launchctl', 'remove', label], check=False)
        return
    command = [str(_target()), '-I', '-m', 'xpedtr.investigator_release', '--worker', str(job), '--commit', args.commit]
    command += ['--incident', args.incident]
    env = [f'XPEDTR_HOME={jobs.parent}', f'PATH={manager._search_path()}']
    result['status'] = 'scheduled'
    _record(job, result, args.incident)
    try:
        if sys.platform == 'darwin':
            _run('launchctl', 'submit', '-l', label, '-o', str(job / 'log'), '-e', str(job / 'log'), '--',
                 '/usr/bin/env', *env, *command)
        else:
            _run('systemd-run', '--user', '--collect', '--unit', label, '--property=Type=exec',
                 f'--property=StandardOutput=append:{job}/log', '--property=StandardError=inherit',
                 '/usr/bin/env', *env, *command)
    except Exception as exc:
        _record(job, {**result, 'status': 'failed', 'reason': str(exc)}, args.incident)
        raise
    print(json.dumps(result))


if __name__ == '__main__':
    main()
