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


def test_automatic_repair_allows_application_fixes_but_excludes_release_boundaries():
    import pytest
    from xpedtr.investigator_release import _repair_paths

    test = 'tests/test_fix.py'
    for module in ('cli', 'mcp_server', 'runtime_policy', 'service', 'scheduler', 'acp', 'transcript'):
        assert _repair_paths([test, f'src/xpedtr/{module}.py']) == [test]
    for module in ('investigator_release', 'investigation_turn', 'release_admission', '__init__', 'db'):
        with pytest.raises(RuntimeError, match='operator review'):
            _repair_paths([test, f'src/xpedtr/{module}.py'])
    for path in ('pyproject.toml', 'formal/scheduler/Recovery.tla', 'src/xpedtr/schema.sql'):
        with pytest.raises(RuntimeError, match='operator review'):
            _repair_paths([test, 'src/xpedtr/scheduler.py', path])
