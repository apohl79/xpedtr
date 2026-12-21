"""One monitor-authorized incident on a persistent investigator member."""

import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass

from . import investigator
from .cli_harness import event_text
from .db import utc_now
from .policy import evaluate_model


@dataclass
class IncidentTurn:
    inbox: str
    factory: str
    member: str
    details: dict
    report: str = ""
    capturing: bool = False
    last_message: str | None = None

    @classmethod
    def pending(cls, con, member):
        row = con.execute(
            """SELECT i.id, i.factory_id, i.status, i.details_json FROM inbox_items i
               JOIN events e ON e.factory_id=i.factory_id AND e.type='health.investigation_queued'
                    AND e.actor='monitor' AND e.member_id=? AND json_extract(e.data_json,'$.inbox_id')=i.id
               WHERE i.kind='operator.alert' AND json_extract(i.details_json,'$.investigator_member_id')=e.member_id
                 AND json_extract(i.details_json,'$.investigation') IN ('queued','running')
               ORDER BY e.id LIMIT 1""",
            (member,),
        ).fetchone()
        return cls(row["id"], row["factory_id"], member, {**json.loads(row["details_json"]), "alert_status": row["status"]}) if row else None

    @property
    def config(self):
        return self.details["investigator_config"]

    def valid(self, con, state):
        if self.details.get('incident') == 'stage_stalled':
            from .stage_accountability import live_alerts
            if self.inbox not in live_alerts(con, self.factory):
                return False
        row = con.execute(
            """SELECT s.value_json, f.policy_json, m.harness_id, model.id, model.cost_class FROM installation_settings s, inbox_items i JOIN factories f ON f.id=i.factory_id
               JOIN members m ON m.factory_id=f.id AND m.id=json_extract(i.details_json,'$.investigator_member_id')
               JOIN models model ON model.id=m.model_id AND model.harness_id=m.harness_id
               WHERE s.key='investigator' AND i.id=? AND f.id=? AND m.id=? AND f.status='active'
                 AND m.status NOT IN ('failed','stopped') AND json_extract(i.details_json,'$.investigation')=?""",
            (self.inbox, self.factory, self.member, state),
        ).fetchone()
        if not row:
            return False
        current = json.loads(row[0])
        policy = json.loads(row["policy_json"])
        return (
            current.pop("enabled", False) is True
            and current == self.config
            and current["model"] == row["id"]
            and current["harness"] == row["harness_id"]
            and policy.get("budget_usd") is None
            and policy.get("network") != "deny"
            and row["cost_class"] != "metered"
            and evaluate_model(policy, row["id"], row["cost_class"]).outcome == "allow"
            and investigator.is_source_available(current["source_dir"])
        )

    def start(self, service):
        with service.db.transaction() as con:
            if not self.valid(con, "queued"):
                return False
            con.execute(
                "UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','running') WHERE id=?",
                (self.inbox,),
            )
            service._event(
                con,
                self.factory,
                "scheduler",
                "health.investigation_started",
                member_id=self.member,
                data={"inbox_id": self.inbox},
            )
            return True

    def finish(self, service, status, advice):
        with service.db.transaction() as con:
            if status == "complete" and not self.valid(con, "running"):
                status, advice = "interrupted", "The incident or investigator configuration changed."
            current = con.execute(
                """SELECT json_extract(details_json,'$.investigation') FROM inbox_items WHERE id=? AND factory_id=?
                   AND json_extract(details_json,'$.investigator_member_id') IS ?""",
                (self.inbox, self.factory, self.member),
            ).fetchone()
            if not current or current[0] not in ('queued', 'running'):
                return
            if current[0] == 'queued' and status in ('interrupted', 'unavailable'):
                # No prompt was started. Retain the incident for safe admission after cooldown.
                status = 'deferred'
            con.execute(
                """UPDATE inbox_items SET details_json=json_patch(details_json, json(?)) WHERE id=?""",
                (json.dumps({"investigation": status, "advice": advice[:16000],
                             "deferred_at": utc_now() if status != 'complete' else None}), self.inbox),
            )
            service._event(
                con, self.factory, "scheduler", "health.investigation_deferred" if status == 'deferred'
                else "health.investigation_finished", member_id=self.member,
                data={"inbox_id": self.inbox, "status": status},
            )

    def observe_acp(self, params, session):
        if not self.capturing or not session or params.get("sessionId") != session:
            return
        update = params.get("update")
        if not isinstance(update, dict) or update.get("sessionUpdate") != "agent_message_chunk":
            return
        content = update.get("content")
        if not isinstance(content, dict) or content.get("type") != "text":
            return
        if "user" not in (content.get("annotations") or {}).get("audience", ["user"]):
            return
        text = content.get("text")
        if isinstance(text, str):
            msg = update.get("messageId")
            if msg and msg != self.last_message:
                self.report = ""
            self.last_message = msg
            self.report = (self.report + text)[-16000:]

    async def observe_cli(self, event):
        if self.capturing and (text := event_text(event)):
            self.report = text[-16000:]
        if (
            self.capturing
            and event.get("type") == "result"
            and not event.get("is_error")
            and isinstance(event.get("result"), str)
        ):
            self.report = event["result"][-16000:]

    async def outcome(self, service, cwd):
        report = self.report.strip()
        if not report:
            return "unavailable", "The investigator returned no report."
        marker = re.fullmatch(r"XPEDTR_RELEASE ([a-f0-9]{40})", report.splitlines()[-1])
        if not marker:
            return "complete", report
        with service.db.connect() as con:
            if not self.valid(con, "running"):
                return "interrupted", "The incident or investigator configuration changed before release."
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "xpedtr.investigator_release",
            "--commit",
            marker[1],
            "--incident",
            self.inbox,
            cwd=cwd,
            env={**os.environ, "XPEDTR_HOME": str(service.db.path.resolve().parent)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.returncode:
            return (
                "unavailable",
                f"{report[:14500]}\nRelease was not scheduled: {(stderr or stdout).decode(errors='replace')[:1200]}",
            )
        receipt = json.loads(stdout)
        if receipt.get("status") != "scheduled" or not isinstance(receipt.get("result"), str):
            return (
                "unavailable",
                f"{report[:14500]}\nRelease helper returned no scheduling receipt; check before retrying.",
            )
        return (
            "complete",
            f"{report[:14500]}\nRelease scheduled, not yet deployed. Result: {receipt['result'][:1200]}",
        )
