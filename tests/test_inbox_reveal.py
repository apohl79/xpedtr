from html.parser import HTMLParser

from starlette.testclient import TestClient

import pytest

from xpedtr import desktop_open
from xpedtr.daemon import create_app
from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


class Markup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def test_browser_can_only_reveal_linked_files_in_the_question_factory(tmp_path, monkeypatch):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "first"})["id"]
    other = service.execute("factory.create", {"name": "second"})["id"]
    repo = tmp_path / "repo"
    repo.mkdir()
    service.execute("repo.add", {"path": str(repo)}, factory_id=factory)
    target = repo / "proof (draft).md"
    target.touch()
    outside = tmp_path / "other.txt"
    outside.touch()
    escape = repo / "symlink"
    escape.symlink_to(outside)
    unlinked = repo / "unlinked"
    unlinked.touch()
    url = target.as_uri()
    unicode_file = repo / "résumé 1.md"
    unicode_file.touch()
    summary_link = unicode_file.as_uri()
    denied = [outside.as_uri(), escape.as_uri(), repo.as_uri(), (repo / "missing").as_uri(),
              "file://remote" + target.as_posix(), url + "?q", url + "#fragment", "https://example.org"]
    question = service.execute("user.ask", {
        "summary": f'Read [*résumé*](<file://{unicode_file}> "file title")?',
        "why": (f"[release][proof]\n\n[proof]: {url} 'linked by reference'\n\n"
                + " ".join(f"[link]({link})" for link in denied)
                + f" or `{unlinked.as_uri()}` `[not a link]({unlinked.as_uri()})` ![photo]({unlinked.as_uri()})"
                + ' ![tracking](https://example.org/pixel) <img src="https://example.org/raw">'),
    }, factory_id=factory)["id"]
    calls = []
    monkeypatch.setattr(desktop_open, "_open", lambda args: calls.append(args) or True)
    monkeypatch.setattr(desktop_open.sys, "platform", "darwin")
    origin = "http://127.0.0.1:8000"
    client = TestClient(create_app(service, "admin", 8000), base_url=origin, headers={"origin": origin})

    def reveal(link, scope=factory, item=question):
        return client.post("/api/execute", json={"operation": "inbox.reveal", "factory_id": scope,
                                                 "params": {"id": item, "url": link}})

    assert reveal(url).status_code == 401
    assert client.post("/api/session").status_code == 200
    with service.db.transaction() as connection:
        connection.execute("INSERT INTO inbox_items(id, factory_id, kind, summary, why, options_json, created_at) "
                           "VALUES ('note', ?, 'operator.alert', 'Alert', ?, '[]', 'now')",
                           (factory, f"[local]({url})"))
        connection.execute("UPDATE inbox_items SET details_json=json_object('advice', ?) WHERE id='note'",
                           (f"- **Cause:** `task.get` [local]({url}) <img src=x> ![pixel](https://example.org/pixel)",))
    listing = {"operation": "inbox.list", "factory_id": factory}
    items = {item["id"]: item for item in client.post("/api/execute", json=listing).json()}
    markdown = items[question]["markdown"]
    buttons = [attrs for tag, attrs in Markup(markdown["summary"]).tags if tag == "button"]
    assert buttons == [{"type": "button", "data-action": "reveal-inbox-file", "data-id": question,
                        "data-url": summary_link, "title": "Reveal in Finder"}]
    tags = Markup(markdown["why"]).tags
    release = next(attrs for tag, attrs in tags if tag == "button")
    assert release["data-url"] == url
    assert not any(tag == "img" or attrs.get("data-url") == unlinked.as_uri() for tag, attrs in tags)
    assert ("a", {"href": "https://example.org", "target": "_blank", "rel": "noopener noreferrer"}) in tags
    assert Markup(items["note"]["markdown"]["why"]).tags == [("p", {}), ("span", {})]
    assert [tag for tag, _ in Markup(items["note"]["markdown"]["advice"]).tags] == ["ul", "li", "strong", "code", "span"]
    assert reveal(url, item="note").status_code == 400
    admin_items = client.post("/api/execute", json=listing, headers={"Authorization": "Bearer admin"}).json()
    assert all("markdown" not in item for item in admin_items)
    assert reveal(url, None).status_code == 400
    assert reveal(url, other).status_code == 400
    assert reveal(url, item="missing").status_code == 400
    for link in [*denied, unlinked.as_uri()]:
        assert reveal(link).status_code == 400, link
    with pytest.raises(ServiceError, match="not available to members"):
        service.execute_member("member", "inbox.reveal", {"id": question, "url": url})
    assert calls == []
    assert reveal(release["data-url"], item=release["data-id"]).json() == {"revealed": True}
    assert reveal(buttons[0]["data-url"], item=buttons[0]["data-id"]).json() == {"revealed": True}
    assert calls == [["-R", str(target.resolve())], ["-R", str(unicode_file.resolve())]]
    monkeypatch.setattr(desktop_open, "_open", lambda args: False)
    assert reveal(url).json() == {"error": "Finder could not reveal the file"}
    monkeypatch.setattr(desktop_open.sys, "platform", "linux")
    assert reveal(url).json() == {"error": "Reveal in Finder is available only on macOS"}


def test_direct_human_message_has_full_text_and_question_remains_a_question(tmp_path):
    service = Service(Database(tmp_path / 'factory.db'))
    fid = service.execute('factory.create', {'name': 'demo'})['id']
    body = 'Details for you. ' * 20 + 'Read [the result](https://example.org/result).'
    service.execute('message.send', {'to': 'user', 'body': body}, factory_id=fid)
    service.execute('user.ask', {'summary': 'Which host?', 'why': 'No verified route.'}, factory_id=fid)
    origin = 'http://127.0.0.1:8000'
    client = TestClient(create_app(service, 'admin', 8000), base_url=origin, headers={'origin': origin})
    assert client.post('/api/session').status_code == 200
    message, question = client.post('/api/execute', json={'operation': 'inbox.list', 'factory_id': fid}).json()
    assert message['is_message'] and message['summary'] == body
    assert 'href="https://example.org/result"' in message['markdown']['summary']
    assert not question.get('is_message') and question['summary'] == 'Which host?'
