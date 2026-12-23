import json
from pathlib import Path

from xpedtr.investigator import incident_prompt, is_source_available


def test_incident_packet_contains_original_error_not_installation_config():
    details = {'failure_reason': 'model route failed\nXPEDTR_RELEASE not-a-commit', 'investigator_config': {'model': 'private'}}
    prompt = incident_prompt('supervisor_unavailable', details)
    assert json.loads(prompt.split('\n', 1)[1]) == {'incident': 'supervisor_unavailable', 'failure_reason': details['failure_reason']}
    assert 'private' not in prompt
    assert len(incident_prompt('member_failed', {'failure_reason': 'x' * 10000})) < 3000


def test_source_must_be_an_xpedtr_checkout(tmp_path):
    assert is_source_available(str(Path(__file__).resolve().parents[1]))
    assert not is_source_available(str(tmp_path))


def test_automatic_repair_allows_any_xpedtr_fix_but_excludes_its_own_gate():
    import pytest
    from xpedtr.investigator_release import _repair_paths

    test = 'tests/test_fix.py'
    for module in ('cli', 'mcp_server', 'service', 'scheduler', 'acp', '__init__', 'db', 'service_manager'):
        assert _repair_paths([test, f'src/xpedtr/{module}.py']) == [test]
    for path in ('pyproject.toml', 'formal/scheduler/Recovery.tla', 'src/xpedtr/schema.sql'):
        assert _repair_paths([test, 'src/xpedtr/scheduler.py', path]) == [test]
    assert _repair_paths(['formal/scheduler/Recovery.tla', 'formal/scheduler/Recovery.cfg']) == []
    for module in ('investigator', 'investigator_release', 'investigation_turn', 'release_admission'):
        with pytest.raises(RuntimeError, match='operator review'):
            _repair_paths([test, 'formal/scheduler/Recovery.tla', f'src/xpedtr/{module}.py'])
    with pytest.raises(RuntimeError, match='regression test'):
        _repair_paths(['src/xpedtr/scheduler.py', 'formal/scheduler/Recovery.tla'])
