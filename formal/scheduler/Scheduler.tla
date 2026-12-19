---------------------------- MODULE Scheduler ----------------------------
EXTENDS Naturals, FiniteSets

Tasks == 1..3
Workers == 1..2
Ticks == 1..2
VARIABLES cap, jobs, awake, queued, reads, up, duplicate
vars == <<cap, jobs, awake, queued, reads, up, duplicate>>

Busy == {w \in Workers : jobs[w] # 0}
Waiting == Tasks \ {jobs[w] : w \in Workers}
Full == Cardinality(Busy) >= cap
Pending == Waiting \ (IF Full THEN queued ELSE awake)
Idle == [i \in Ticks |-> {}]

Init == /\ cap \in 1..2
        /\ jobs = [w \in Workers |-> 0]
        /\ awake = {} /\ queued = {}
        /\ reads = Idle /\ up = TRUE /\ duplicate = FALSE

\* Preflight is not protected by the write transaction.
Read(i) == /\ up /\ reads[i] = {} /\ Pending # {}
           /\ reads' = [reads EXCEPT ![i] = Pending]
           /\ UNCHANGED <<cap, jobs, awake, queued, up, duplicate>>

Commit(i) ==
    LET emit == Pending  \* Recompute under BEGIN IMMEDIATE, not reads[i].
    IN /\ up /\ reads[i] # {}
       /\ duplicate' = (emit \cap (IF Full THEN queued ELSE awake) # {})
       /\ awake' = IF Full THEN awake ELSE awake \cup emit
       /\ queued' = IF Full THEN queued \cup emit ELSE queued \ emit
       /\ reads' = [reads EXCEPT ![i] = {}]
       /\ UNCHANGED <<cap, jobs, up>>

Assign(w,t) == /\ up /\ ~Full /\ w \notin Busy /\ t \in Waiting
               /\ jobs' = [jobs EXCEPT ![w] = t]
               /\ awake' = IF Cardinality(Busy) + 1 = cap THEN {} ELSE awake \ {t}
               /\ queued' = queued \ {t}
               /\ UNCHANGED <<cap, reads, up, duplicate>>

Release(w) == /\ up /\ w \in Busy
              /\ jobs' = [jobs EXCEPT ![w] = 0]
              /\ UNCHANGED <<cap, awake, queued, reads, up, duplicate>>

Resize == /\ up /\ cap' = 3 - cap /\ Cardinality(Busy) <= cap'
          /\ awake' = IF Cardinality(Busy) = cap' THEN {} ELSE awake
          /\ UNCHANGED <<jobs, queued, reads, up, duplicate>>

Restart == /\ up' = ~up /\ reads' = Idle
           /\ UNCHANGED <<cap, jobs, awake, queued, duplicate>>

Next == Restart \/ Resize \/ (\E i \in Ticks : Read(i) \/ Commit(i))
        \/ (\E w \in Workers : Release(w) \/ (\E t \in Tasks : Assign(w,t)))
Spec == Init /\ [][Next]_vars /\ (\A i \in Ticks : WF_vars(Read(i)) /\ WF_vars(Commit(i)))
Capacity == Cardinality(Busy) <= cap
UniqueAssignment == Cardinality(Busy) = Cardinality(Tasks \ Waiting)
ValidNotifications == ~duplicate /\ awake \subseteq Waiting /\ queued \subseteq Waiting
                      /\ (Full => awake = {}) /\ awake \cap queued = {}
Progress == \A t \in Tasks : (<>[](up /\ ~Full /\ t \in Waiting)) => <>[](t \in awake)
=============================================================================
