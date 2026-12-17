from xpedtr import desktop_open


def test_claude_and_codex_use_deep_links_and_xkodr_falls_back(monkeypatch):
    calls = []
    monkeypatch.setattr(desktop_open.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_open, "_app", lambda *names: names[0])
    monkeypatch.setattr(desktop_open, "_open", lambda args: calls.append(args) or True)
    assert desktop_open.open_in_desktop_app("cli-claude", "abc-1", "claude") == "Claude"
    assert desktop_open.open_in_desktop_app("cli-codex", "t 1", "codex") == "Codex"
    assert desktop_open.open_in_desktop_app("acp", "x", "gemini") is None
    assert calls == [["claude://resume?session=abc-1"], ["codex://threads/t%201"]]


def test_missing_app_falls_back(monkeypatch):
    monkeypatch.setattr(desktop_open, "_app", lambda *names: None)
    assert desktop_open.open_in_desktop_app("cli-claude", "abc", "claude") is None


def test_xkodr_only_activates_the_desktop_app(monkeypatch):
    calls = []
    monkeypatch.setattr(desktop_open, "_app", lambda *names: names[0])
    monkeypatch.setattr(desktop_open, "_open", lambda args: calls.append(args) or True)
    assert desktop_open.open_in_desktop_app("acp", "t", "xkodr") == "Xkodr"
    assert calls == [["-a", "Xkodr"]]
