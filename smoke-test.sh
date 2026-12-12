# Step 1: Deploy 1 app with 10 PVCs
python3 test/scale/scale.py --apps 1 deploy --pvcs 10

# Step 2: Protect the application (creates Placement & DRPC, waits until Protected)
python3 test/scale/scale.py --apps 1 protect

# Step 3: Check resource counts and VRG status
python3 test/scale/scale.py --apps 1 stats

# Step 4: Failover to dr2
python3 test/scale/scale.py --apps 1 failover --target dr2

# Step 5: Relocate back to dr1
python3 test/scale/scale.py --apps 1 relocate --target dr1

# Step 6: Cleanup after smoke test
python3 test/scale/scale.py --apps 1 cleanup


oc get drpc -n ramen-ops --context hub -w

oc get vrg -A --context dr1
oc get vrg -A --context dr2


# ReplicationSources on primary (dr1)
oc get replicationsource -A --context dr1

# ReplicationDestinations on secondary (dr2)
oc get replicationdestination -A --context dr2
