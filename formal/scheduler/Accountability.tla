-------------------------- MODULE Accountability --------------------------
EXTENDS Naturals

\* One active card. The revision is the last claim, transition or unblock.
\* Revision 2 can replace 1 even if the worker and stage stay the same.
Roles == {"implementer", "reviewer", "verifier", "integrator", "team-lead"}
VARIABLES rev, owner, finished, busy, ack, level, due, delivered, wake, up, gate, incident
board == <<rev, owner, finished, ack, level, due, delivered, wake>>
vars == <<board, busy, up, gate, incident>>

Fresh(r) == /\ rev' = r
            /\ owner' \in IF r = 0 THEN {"none"} ELSE Roles
            /\ finished' = FALSE /\ ack' = FALSE
            /\ level' = 0 /\ due' = FALSE /\ delivered' = FALSE
            /\ busy' = FALSE /\ gate' = "unknown"

Init == /\ rev = 1 /\ owner \in Roles
        /\ finished = FALSE /\ busy = FALSE /\ ack = FALSE /\ level = 0 /\ due = FALSE /\ delivered = FALSE
        /\ wake = <<0,0>> /\ up = TRUE /\ gate = "unknown" /\ incident = FALSE

Disposition == /\ up /\ rev # 0
               /\ \E r \in {0,2} \ {rev} : Fresh(r)
               /\ UNCHANGED <<up, wake, incident>>

\* A retained assignment changes the episode but not the last claim/unblock.
Advance == /\ up /\ rev = 1 /\ rev' = 2
           /\ level' = 0 /\ due' = FALSE /\ delivered' = FALSE
           /\ UNCHANGED <<owner, finished, busy, ack, wake, up, gate, incident>>

\* Restart between turns invalidates the probe, not the escalation clock.
Restart == /\ ~busy /\ up' = ~up /\ gate' = "unknown"
           /\ UNCHANGED <<board, busy, incident>>
Probe == /\ up /\ gate # "verified" /\ gate' = "verified"
         /\ UNCHANGED <<board, busy, up, incident>>
McpFailure == /\ up /\ gate' = "failed" /\ incident' = TRUE /\ busy' = FALSE
              /\ UNCHANGED <<board, up>>
Investigate == /\ up /\ incident /\ incident' = FALSE
               /\ UNCHANGED <<board, busy, up, gate>>
Start == /\ up /\ rev # 0 /\ ~busy /\ gate = "verified" /\ busy' = TRUE
         /\ UNCHANGED <<board, up, gate, incident>>
Finish == /\ busy /\ busy' = FALSE /\ finished' = TRUE
          /\ UNCHANGED <<rev, owner, ack, level, due, delivered, wake, up, gate, incident>>
Ack == /\ up /\ (busy \/ finished) /\ ~ack /\ ack' = TRUE
       /\ UNCHANGED <<rev, owner, finished, busy, level, due, delivered, wake, up, gate, incident>>

\* Levels: current owner, lead, supervisor, persistent investigation incident.
FiveMinutes == /\ level \in 1..2 /\ ~due /\ due' = TRUE
               /\ UNCHANGED <<rev, owner, finished, busy, ack, level, delivered, wake, up, gate, incident>>
Eligible == up /\ finished /\ ~busy
Escalate ==
    /\ Eligible /\ (level = 0 \/ due)
    /\ \E lead, supervisor \in BOOLEAN :
          level' = IF level = 0 /\ lead /\ owner # "team-lead" THEN 1
                   ELSE IF level < 2 /\ supervisor THEN 2 ELSE 3
    /\ due' = FALSE /\ delivered' = FALSE
    /\ UNCHANGED <<rev, owner, finished, busy, ack, wake, up, gate, incident>>

\* One scheduler snapshot can go stale between selection and prompting.
ReadWake == /\ Eligible /\ level \in 1..2 /\ wake' = <<rev, level>>
            /\ UNCHANGED <<rev, owner, finished, busy, ack, level, due, delivered, up, gate, incident>>
Deliver == /\ Eligible /\ wake = <<rev, level>> /\ level \in 1..2
           /\ ~delivered /\ delivered' = TRUE /\ wake' = <<0,0>>
           /\ UNCHANGED <<rev, owner, finished, busy, ack, level, due, up, gate, incident>>
Next == Disposition \/ Advance \/ Restart \/ Probe \/ McpFailure \/ Start \/ Finish \/ Ack
        \/ FiveMinutes \/ Escalate \/ ReadWake \/ Deliver \/ Investigate
Spec == Init /\ [][Next]_vars /\ WF_vars(FiveMinutes) /\ WF_vars(Escalate)

ContinuousOwnership == rev # 0 => owner \in Roles
OperationalReadiness == busy => gate = "verified"
FailureReported == [][McpFailure => incident' /\ gate' = "failed"]_vars
RestartSafety == [][Restart => gate' = "unknown" /\ UNCHANGED <<board, incident>>]_vars
RetainedTurnEvidence == [][Advance => UNCHANGED <<owner, finished, busy>>]_vars
NoDuplicateDelivery == [][(Deliver => ~delivered /\ delivered')
                          /\ ((delivered /\ rev' = rev /\ level' = level) => delivered')]_vars
NoSilentCompletion == [][(Finish => finished') /\ (Ack => UNCHANGED finished)
                         /\ ((Finish \/ Ack) => UNCHANGED <<rev, owner, level, due>>)]_vars
EscalationOrder == [][Escalate => level' > level /\ (level = 0 \/ due) /\ ~due']_vars
NoStaleIntervention == [][(Deliver => wake[1] = rev /\ wake[2] = level)
                           /\ ((Deliver \/ Escalate) => ~busy /\ finished)]_vars
StageProgress == \A r \in 1..2 : (<>[](rev = r /\ Eligible)) => <>[](level > 0)
EscalationProgress == \A r \in 1..2 : (<>[](rev = r /\ Eligible /\ level > 0)) => <>[](level = 3)
=============================================================================
