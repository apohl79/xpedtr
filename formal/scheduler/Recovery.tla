------------------------------ MODULE Recovery ------------------------------
EXTENDS Naturals, Sequences

\* A failed saved coordinator with an outstanding notification, a released card,
\* and two competing diagnostics. Ticks abstract the retry/review cooldowns.
VARIABLES up, session, alert, handoff, card, queue, running, due, priority
vars == <<up,session,alert,handoff,card,queue,running,due,priority>>
Init == /\ up = TRUE /\ session \in {"failed","uncertain"} /\ alert = TRUE
        /\ handoff = TRUE /\ card \in {"released","question"}
        /\ queue = <<1,2>> /\ running = 0 /\ due = FALSE /\ priority = FALSE
Restart == /\ up' = ~up
           /\ UNCHANGED <<session,alert,handoff,card,queue,running,due,priority>>
Resume == /\ up /\ session = "failed" /\ session' = "starting"
          /\ UNCHANGED <<up,alert,handoff,card,queue,running,due,priority>>
Probe == /\ up /\ session = "starting" /\ session' \in {"verified","failed"}
         /\ alert' = (session' # "verified")
         /\ UNCHANGED <<up,handoff,card,queue,running,due,priority>>
Pickup == /\ up /\ session = "verified" /\ handoff /\ handoff' = FALSE
          /\ UNCHANGED <<up,session,alert,card,queue,running,due,priority>>
\* Review is not consent, assignment, or a successful diagnosis.
Outstanding == card # "assigned" \/ handoff \/ alert
Deadline == /\ up /\ ~due /\ due' = TRUE /\ UNCHANGED priority
            /\ UNCHANGED <<up,session,alert,handoff,card,queue,running>>
FailAgain == /\ up /\ session = "verified" /\ session' = "failed" /\ alert' = TRUE
             /\ UNCHANGED <<up,handoff,card,queue,running,due,priority>>
Traffic == /\ up /\ ~priority /\ priority' = TRUE
           /\ UNCHANGED <<up,session,alert,handoff,card,queue,running,due>>
Review == /\ up /\ due /\ Outstanding /\ due' = FALSE /\ priority' = FALSE
          /\ UNCHANGED <<up,session,alert,handoff,card,queue,running>>
Answer == /\ up /\ card = "question" /\ card' = "released"
          /\ UNCHANGED <<up,session,alert,handoff,queue,running,due,priority>>
Assign == /\ up /\ session = "verified" /\ card = "released" /\ card' = "assigned"
          /\ UNCHANGED <<up,session,alert,handoff,queue,running,due,priority>>
Start == /\ up /\ running = 0 /\ queue # <<>>
         /\ running' = Head(queue) /\ queue' = Tail(queue)
         /\ UNCHANGED <<up,session,alert,handoff,card,due,priority>>
Finish == /\ up /\ running # 0 /\ running' = 0
          /\ queue' \in {queue,Append(queue,running)}
          /\ UNCHANGED <<up,session,alert,handoff,card,due,priority>>
Turn == Traffic \/ Review
Next == Deadline \/ FailAgain \/ Resume \/ Probe \/ Pickup \/ Turn \/ Answer \/ Assign \/ Start \/ Finish \/ Restart
Spec == Init /\ [][Next]_vars /\ WF_vars(Resume) /\ WF_vars(Probe) /\ WF_vars(Pickup)
        /\ WF_vars(Deadline) /\ WF_vars(Turn) /\ WF_vars(Start) /\ WF_vars(Finish)
VerifiedRecovery == ~alert => session = "verified"
ProtectedWait == [][(card = "question" /\ card' # card) => Answer]_vars
NoBlindReplay == [][(session = "uncertain") => UNCHANGED <<session,handoff>>]_vars
HandoffProgress == (<>[](up /\ session = "verified")) => <>~handoff
RetryProgress == (<>[]up) => []((session = "failed") => <>(session = "starting"))
ReviewProgress == (<>[](up /\ Outstanding)) => []<><<Review>>_vars
FairInvestigation == (<>[]up) => \A i \in 1..2 : [](i \in {queue[k] : k \in DOMAIN queue} => <>(running = i))
=============================================================================
