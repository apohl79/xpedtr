-------------------------- MODULE MemberRecovery --------------------------
\* Target protocol. Slots stand for any role, not particular session IDs.
Members == {"a", "b"}
Probing == {"resuming", "replacing"}
VARIABLES up, available, phase, session, handoff
vars == <<up, available, phase, session, handoff>>

Init == /\ up = TRUE
        /\ available = Members
        /\ phase = [m \in Members |-> "ready"]
        /\ session = [m \in Members |-> "saved"]
        /\ handoff = [m \in Members |-> "pending"]

ChangeAvailability == /\ available' \in (SUBSET Members) \ {available}
                      /\ UNCHANGED <<up,phase,session,handoff>>
Restart == /\ up' = ~up
           /\ phase' = [m \in Members |-> IF phase[m] \in Probing THEN "queued" ELSE phase[m]]
           /\ UNCHANGED <<available,session,handoff>>

Fail(m) == /\ up /\ phase[m] = "ready"
           /\ phase' = [phase EXCEPT ![m] = "queued"]
           /\ session' \in {[session EXCEPT ![m] = "saved"], [session EXCEPT ![m] = "lost"]}
           /\ handoff' \in {handoff, [handoff EXCEPT
                  ![m] = IF @ = "pending" THEN "quarantined" ELSE @]}
           /\ UNCHANGED <<up,available>>
LoseSession(m) == /\ phase[m] # "ready" /\ session[m] = "saved"
                  /\ session' = [session EXCEPT ![m] = "lost"]
                  /\ phase' = [phase EXCEPT ![m] = "queued"]
                  /\ UNCHANGED <<up,available,handoff>>
Launch(m) == /\ up /\ phase[m] = "queued"
             /\ phase' = [phase EXCEPT
                    ![m] = IF session[m] = "saved" THEN "resuming" ELSE "replacing"]
             /\ UNCHANGED <<up,available,session,handoff>>
Probe(m) == /\ up /\ phase[m] \in Probing
            /\ phase' = [phase EXCEPT ![m] = IF m \in available THEN "ready" ELSE "queued"]
            /\ session' = [session EXCEPT ![m] = IF m \in available THEN "saved" ELSE @]
            /\ UNCHANGED <<up,available,handoff>>
Deliver(m) == /\ up /\ m \in available /\ phase[m] = "ready" /\ handoff[m] = "pending"
              /\ handoff' = [handoff EXCEPT ![m] = "delivered"]
              /\ UNCHANGED <<up,available,phase,session>>

Next == ChangeAvailability \/ Restart \/
        (\E m \in Members : Fail(m) \/ LoseSession(m) \/ Launch(m) \/ Probe(m) \/ Deliver(m))
Spec == Init /\ [][Next]_vars
        /\ \A m \in Members : WF_vars(Launch(m)) /\ WF_vars(Probe(m))

TypeOK == /\ up \in BOOLEAN /\ available \subseteq Members
          /\ phase \in [Members -> {"ready","queued"} \cup Probing]
          /\ session \in [Members -> {"saved","lost"}]
          /\ handoff \in [Members -> {"pending","quarantined","delivered"}]
VerifiedBeforeReady == \A m \in Members :
    [][(phase[m] # "ready" /\ phase'[m] = "ready") =>
        (up /\ m \in available /\ phase[m] \in Probing)]_vars
NoDeliveryBeforeReady == \A m \in Members :
    [][(handoff[m] # "delivered" /\ handoff'[m] = "delivered") =>
        (up /\ m \in available /\ phase[m] = "ready" /\ handoff[m] = "pending")]_vars
NoBlindReplay == \A m \in Members :
    [][handoff[m] = "quarantined" => handoff'[m] = "quarantined"]_vars

\* Even after repeated failures or a lost saved session, recover each member
\* once the factory and that member's recovery dependencies stay available.
NoPermanentFailure == \A m \in Members :
    (<>[](up /\ m \in available)) => ((phase[m] # "ready") ~> (phase[m] = "ready"))
=============================================================================
