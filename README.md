# SAP HA checks on AWS

Run one sample of a Linux S/4HANA landscape, or repeat it every five minutes with the included systemd timer. Each sample combines EC2 health and zone placement with local observations from the SAP and Pacemaker hosts. This package contains no credentials or customer inventory.

**Start offline.** Python 3.9+ on the runner is sufficient. From the extracted project directory, run

```sh
python3 runner.py demo
python3 runner.py demo --scenario degraded
python3 runner.py demo --scenario failover
python3 runner.py demo --scenario unknown
python3 -m unittest discover -s tests -v
```

Open `demo-degraded/report.html` for a simulated loss of replication, an unhealthy ERS and a failed AAS dispatcher. The degraded demo intentionally exits 2 and the missing-data demo exits 3. The failover demo swaps the roles in synthetic observations only. No demo calls AWS or local SAP commands. Prebuilt HTML and JSON samples are in `examples/`.

## Supported landscape

One SID per run, in one standard commercial AWS account and Region. Use two dedicated EC2 nodes for scale-up HANA System Replication, two other EC2 nodes for clustered ABAP central services, one PAS and at least one AAS, up to 50 hosts total. Each host has a unique physical short name and a single inventory role. Both clusters use Pacemaker, with one active fencing resource or more per cluster. The default baseline expects two healthy Availability Zones per tier and synchronous replication.

| Layer | Evidence and decision |
| --- | --- |
| EC2 | Checks running state, system and instance status, attached EBS status when reported, plus placement by tier. |
| Pacemaker | Reads both views of both clusters. Checks member health, quorum, controller, maintenance and stop flags, fencing setting, active STONITH resource, failed actions, unmanaged or inactive primitives and role agreement. |
| HANA | Requires one primary, one peer in the configured mode and matching Pacemaker promotion. Checks nameservers, the primary index server, site IDs, peer mode, peer source, overall and peer ACTIVE status and SAP script exit 15. |
| ASCS and ERS | Locates owners by primitive resource ID. Requires separate nodes, message server and enqueue server on ASCS, and enqueue replicator on ERS. Supports ENSA1 and ENSA2 process names. Flags observed duplicate green processes. An inactive non-owner need not answer. |
| PAS and AAS | Checks every configured instance for a green dispatcher and all other reported processes. Counts distinct zones with confirmed healthy app instances and EC2 status. |

This is a strict baseline for dedicated clusters. Review intentional inactive resources, optional gray processes and maintenance periods against local policy. Multi-target or scale-out HANA, colocated application instances, third cluster members, Windows and cross-Region DR require adaptation.

## Prepare a nonproduction run

1. Use an independent Linux monitoring host with Python 3.9+ and AWS CLI v2. Use a dedicated role or approved temporary credentials. Confirm all target nodes are online in Systems Manager, have the required Systems Manager instance permissions and network access, and expose Python 3 at `/usr/bin/python3`, `runuser` and SAP Host Agent. Cluster hosts need Pacemaker XML output via `crm_mon --one-shot --inactive --output-as=xml`. HANA hosts need `hdbnsutil` and `HDBSettings.sh` under the instance tree or, for the latter, on the SAP user's login PATH.
2. Copy the example to an inventory file outside source control. Replace every sample account, Region, instance ID, hostname, SID, instance number and Pacemaker identifier. Use two-digit strings for instance numbers. Enter lowercase physical short hostnames matching both the OS and Pacemaker. Use the HANA **primitive** ID within the promotable clone and the two SAPInstance primitive IDs within the ASCS and ERS groups. Include the exact case and omit clone suffixes such as `:0`. The HANA modes are SYNC, SYNCMEM and ASYNC. Select the mode your design requires. Never store passwords or keys here.
3. Pick a fresh private SSM document name starting with `SapHaCheck-`. Build locally and review both generated JSON files. The build makes no AWS calls.

```sh
umask 077
cp landscape.example.json ../landscape.json
# Edit ../landscape.json before building.
python3 runner.py build --config ../landscape.json
```

4. Through your AWS change process, use a deployment identity to create the reviewed Systems Manager **Command** document in the target account and Region. The following example uses the exact name and Region from the configuration. Check the account before creating anything.

```sh
aws sts get-caller-identity
REGION=$(python3 -c 'import json; print(json.load(open("../landscape.json"))["region"])')
DOC=$(python3 -c 'import json; print(json.load(open("../landscape.json"))["document"])')
aws ssm create-document --name "$DOC" --region "$REGION" --document-type Command \
  --document-format JSON --content file://build/document.json
```

5. Apply the reviewed `build/runner-policy.json` to a dedicated runner role using your normal IAM process. Keep document creation, updates, deletion and policy editing out of the runner role. The policy scopes SendCommand to the document and listed instances. The two regional read actions use a wildcard resource. Review access to other invocation outputs in the Region. The runner pins version 1 and validates a fingerprint of the probe and configuration on return. Use a new document name and reviewed policy for each revision. Protect the document against replacement. Do not grant the runner unrestricted shell documents.
6. Run once as the runner identity. The example inventory is blocked from live mode. Check the report against the SAP and cluster consoles before enabling any timer.

```sh
python3 runner.py live --config ../landscape.json --out reports
```

The SSM agent executes a fixed, parameter-free probe with elevated local privileges. SAP commands run as the relevant SID administrator. The checker sends remote commands, creates SSM history and writes reports. It never requests a takeover, fencing operation, cluster cleanup, service restart or change to SAP configuration. Protect the inventory, SSM command history, logs and reports as internal operational data. Keep them out of public Git repositories.

## Schedule after validation

The sample units expect a dedicated unprivileged Linux user and group named `sapha`, Python 3.9+ at `/usr/bin/python3`, and a runner role available to this service. Adapt the paths if needed. For a new installation on a monitoring host, from the project directory, with the validated inventory in the parent directory, an administrator can use

```sh
sudo install -d -m 0755 /opt/sap-ha-check
sudo install -m 0644 runner.py checks.py probe.py /opt/sap-ha-check/
sudo install -d -m 0750 -g sapha /etc/sap-ha-check
sudo install -m 0640 -g sapha ../landscape.json /etc/sap-ha-check/landscape.json
sudo install -m 0644 deploy/sap-ha-check.service deploy/sap-ha-check.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start sap-ha-check.service
sudo journalctl -u sap-ha-check.service -n 40
# Enable only after reviewing the one-shot result.
sudo systemctl enable --now sap-ha-check.timer
systemctl list-timers sap-ha-check.timer
```

Stop future samples with `sudo systemctl disable --now sap-ha-check.timer`. The timer schedules by activation time. A running service cannot be started a second time concurrently by this timer. To monitor multiple SIDs, give each a separate inventory, document, unit name and report directory.

## Operations and interpretation

Each run replaces `report.json` and `report.html` individually via atomic renames. The service writes to `/var/lib/sap-ha-check/`. Use JSON as the monitoring input. The top-level fields are `utc`, `mode`, `sid`, `region`, `status` and `checks`. Each check has a layer, check name, status and detail. Forward nonzero exits or the JSON to your existing monitoring platform. No email, ticket or webhook is sent. Independently alert if a live report is missing or older than ten minutes, since a failed scheduler cannot report on itself.

| Exit | Meaning | First response |
| --- | --- | --- |
| 0 / OK | All evaluated checks passed. | Verify the sample is fresh and mode is live. |
| 2 / CRITICAL | A definite fault or baseline violation exists. | Review both cluster views and SAP status. Follow the approved incident procedure. |
| 3 / UNKNOWN | Required evidence is missing or could not be parsed. | Check SSM delivery, CLI identity, document version, SAP user environment and XML layout. |

A confirmed fault outranks missing evidence. Review every row. During a transition, independently collected observations can temporarily disagree. Confirm state from both sides. Never initiate a takeover from a single sample. A simulated dual-primary result tests detection only.

**Limits.** These signals cannot prove fencing works, that enqueue locks are replicated, that every tenant accepts SQL, that a virtual IP or load balancer routes traffic, that login groups have capacity, or that recovery time and data loss targets are met. No application login or failover test is performed. Validate those separately in a controlled environment. Before production, compare actual local SAP and Pacemaker outputs on your specific software versions with the supported fields. The supplied tests use synthetic fixtures and mocked AWS responses.

## References

- [AWS HANA HA and DR deployment patterns](https://docs.aws.amazon.com/sap/latest/sap-hana/hana-ops-ha-dr.html)
- [SAP HANA System Replication Guide, SPS 08](https://help.sap.com/doc/c81e9406d08046c0a118c8bef71f6bdc/2.0.08/en-US/SAP_HANA_System_Replication_Guide_en.pdf)
- [SAPControl command reference](https://help.sap.com/saphelp_scm700_ehp02/helpdata/en/47/1d6feeff6e0d46e10000000a155369/content.htm)
- [EC2 instance status fields](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_InstanceStatus.html)
- [Systems Manager Run Command access](https://docs.aws.amazon.com/systems-manager/latest/userguide/run-command-setting-up.html)
- [SSM invocation results and limits](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_GetCommandInvocation.html)
