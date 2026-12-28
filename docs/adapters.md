# Adding a database adapter

DBMetron uses one experiment runner for database engines that support YCSB CoreWorkload presets A–F and custom mixes. Apache Cassandra is the only engine included in this release. To integrate another engine, start with a compatible YCSB binding. The binding must support loading data, reporting successful inserts, and measuring reads and updates.

## Component map

All paths in this table are relative to the `dbmetron/` Python package.

| Module | Responsibility |
| --- | --- |
| `adapters/base.py` | `Adapter` and `EndpointAdapter` interfaces |
| `adapters/__init__.py` | Explicit registry of trusted implementations |
| `adapters/cassandra.py` | Managed Cassandra containers, CQL, nodetool, seed selection, replication, and consistency |
| `adapters/cassandra_ip.py` | CQL identity checks, isolated keyspaces, and YCSB connection settings for an existing cluster |
| `connections.py` | IPv4 address parsing, port validation, optional SSH checks, and saved connection profiles |
| `settings.py` | Field definitions, validation, paths, and persisted state |
| `api.py` and `web/` | HTTP endpoints and forms generated from the adapter's field definitions |
| `access.py` | Transient SSH sessions scoped to the current browser tab, IP address, port and Linux username |
| `job.py`, `remote.py`, `cluster.py` | Single-job scheduling, SSH commands, and cluster operations |
| `experiment.py` | Measurement phases, topology changes, run identifiers, and exports |
| `workloads/ycsb.py` | Workload generation, process management, interval parsing, and phase statistics |
| `validation.py` | Trial preflight, strict gates and per-stage monitoring evidence |
| `probe.py`, `metrics.py` | Linux and cgroup v2 counters, sample differences, and time-weighted summaries |

## Database selection

The chooser reads `GET /api/engines`. Its `databases` map contains the union of registered managed and IP adapters. An engine can offer one or both modes. Keep the same key, display label and `summary` on paired adapters. The interface renders the protocol and default port, the supported modes and the labels from the adapter's own test fields.

For IP mode, define `hint` and an `identity_fields` mapping from verified node attributes to table headings. For managed mode, set `load_warning` to describe the actual consequences of a fresh load. Set `supports_join=True` only if the adapter implements both `check_join(members, peer, cluster)` and `join(members, peer, cluster)`. The first checks the active cluster and stages the host. The second must verify the new membership before returning the final status. Reuse the common monitoring implementation in [recording.py](../dbmetron/recording.py).

## Managed clusters

1. Create a subclass of `Adapter` in `dbmetron/adapters/<key>.py`. Choose a stable lowercase `key` using letters, digits, and underscores. Provide a display `label`, a unique `container` name, and a fully qualified Java class name in `binding`. Leave `legacy_layout=False` to isolate the engine's settings in `labdata/engines/<key>/`. Managed Cassandra retains the original directory layout.
2. Define `cluster_fields`, `node_fields`, and `test_fields` with the `number`, `choice`, `string`, and `flag` helpers from `settings.py`. Use unique field identifiers that avoid existing shared fields and HTML IDs. Implement cross-field constraints in `validate_node` and `validate_test`.
3. Include `gb` and every parameter that invalidates a loaded dataset in `dataset_fields`. A changed signature triggers a request to confirm a new data load.
4. Implement the required methods below. For an initial fixed-topology implementation, leave `actions` at its default value of `none`. Use `JOB.say` for progress, `JOB.sleep` or `JOB.checkpoint` for cancellable waits, and `LabError` for operator-facing errors.
5. Extract the binding distribution to `ycsb/<key>/` with its `lib/` and `workloads/` directories. The runner falls back to the shared YCSB root when there is no engine-specific `lib/` directory. Separate dependency trees help prevent driver version conflicts.
6. Import the class and add an instance to `ADAPTERS` in `dbmetron/adapters/__init__.py`. Keep Cassandra first for compatibility with existing results. Restart the controller and check `GET /api/engines`. The dashboard uses that response to populate the database selector and configuration forms.
7. Test a small dataset with each workload. Check failure reporting and confirm the binding's insert counts match the intended record count. The `Stub` class in [test_dbmetron.py](../tests/test_dbmetron.py) demonstrates offline testing.

### Required methods

| Method | Expected behavior |
| --- | --- |
| `launch(node, seed, cluster)` | Start a node with the configured CPU, memory, network, and data directory. |
| `stop(node)` | Stop the database while retaining its data. |
| `status(node)` | Return the cluster status for display and export. |
| `wipe(node, cluster)` | Restrict deletion to the engine's dedicated data subdirectory. |
| `prepare(nodes, test)` | Check load prerequisites and create the schema expected by the binding. |
| `properties(nodes, test)` | Return connection properties and engine-specific binding options. |

The shared runner owns record count, field sizes, operation percentages, key distribution, thread counts, target throughput, reporting intervals, and metric definitions. It rejects conflicting properties. A load succeeds only when the process exits successfully, the successful insert count matches the requested number of records, and no insert failures are reported.

### Optional behavior

- Use `preflight`, `image`, `ready`, `tune`, `loaded`, `settle`, and `estimate` for topology checks, version capture, readiness, tuning, and storage estimates.
- To support joining, register `add` in `actions`, implement `stage`, and make sure `launch` and `ready` handle an existing cluster. The optional `cleanup` hook can return additional summary fields.
- To support removal, register `remove` and implement `leave`. Return once the node has completed its normal departure. The runner calls `stop` after measurement.
- If the first node is a protected seed, set `seed=True` and enforce the same restriction in `validate_test` that the dashboard applies to the target selector.

## Existing clusters by IP

An `EndpointAdapter` and `IPStore` use the same workload generator, measurement windows, collector, and exports. The base class blocks `launch`, `stop`, and `wipe`. Keep the topology action set to `none`.

Register the implementation in `IP_ADAPTERS`. If a managed adapter exists for the same database, use its key. Declare `protocol`, `default_port`, and `namespace_label`. Use [ExistingCassandra](../dbmetron/adapters/cassandra_ip.py) as a reference.

- `identify(nodes)` verifies each endpoint and its cluster membership. Return one entry per address in input order with `host_id`, `cluster_name`, `version`, `datacenter`, and `known_nodes`.
- `preflight(nodes, test, status)` rechecks node identities before any benchmark writes.
- `select_dataset(test, previous)` chooses a reusable dataset or generates an isolated name. Include the dataset identifier in `dataset_fields`. Keep control of namespace selection on the server.
- `prepare` creates the benchmark schema. `properties` supplies the driver with the addresses, port, and dataset name.

### Connection API

Use `?engine=cassandra&mode=ip` on each IP-mode request. The API defaults to `mode=managed` for compatibility. The dashboard initially selects IP mode on a new browser.

| Request | Purpose |
| --- | --- |
| `POST /api/ssh/login` | Send a single node's `ip`, `user`, optional `ssh_port` and `password`. For an unknown host, verify the returned `fingerprint` independently before resubmitting it with the same login. Keep the resulting `session` in tab memory and pass it in `X-DBMetron-SSH` on subsequent POSTs. |
| `POST /api/ssh/logout` | Close the password sessions for that handle. |
| `POST /api/connect` | Validate `ips`, a shared `port`, optional `ssh_port`, `ssh_key`, `ssh_user` and an optional `ssh_users` map of registered IPs to SSH login overrides. The response contains a new `profile` identifier. |
| `POST /api/node/info` | Read live inventory for a recently checked IP using its `node_token` and `ip`. All node routes require this pair and the original SSH context. |
| `POST /api/node/install` | In IP mode, select `kind` as `native` or `docker` and explicitly confirm. Boolean `network` opts into private CQL. Boolean `engine` approves installing Docker on Ubuntu. |
| `POST /api/node/settings` | Submit the detected `kind` to retrieve supported settings and the revision. Optional `elevated` requests a sudo read. |
| `POST /api/node/save` | Submit the same `kind`, current `revision`, whitelisted integer `changes` and explicit confirmation. Returns the backup path. |
| `POST /api/node/config` | Read the detected `kind`'s full YAML, heap sizes, file revision and node-local backup IDs. Treat this response as confidential. |
| `POST /api/node/apply` | Confirm the same `kind` and `revision`, a YAML `document` up to 512 KiB and a `heap` object with `initial` and `maximum` in MiB. An empty object requests defaults. |
| `POST /api/node/restore` | Confirm `kind`, current `revision` and an available `backup_id` from this node. Restart separately after saving or restoring. |
| `POST /api/node/space_scan` | Submit the detected `kind` and an optional `sudo_password`. Returns removable `items` with `key`, `label`, `bytes`, `files` and `host` (system files). |
| `POST /api/node/space_clean` | Confirm the same `kind` and the selected item keys in `items`. Returns `freed` and `remaining` bytes. |
| `POST /api/node/restart` | Submit the detected `kind` and explicit confirmation. A successful response includes the readiness check in `ready`. |
| `POST /api/provision/check` | Inspect SSH access, local database evidence and missing monitoring tools. IP mode takes the connection form under `connection`. Managed mode reads saved hosts. |
| `POST /api/provision/verify` | Inspect dependencies and collect paired counters from ready hosts. |
| `POST /api/provision/install` | Supply the unchanged connection, a fresh review token, selected IPs in `selected` and explicit `confirm: true`. An optional `sudo_passwords` object maps selected IPs to one-request passwords. The server controls all package names and operations. |
| `POST /api/clean/review` | Cassandra only. Supply the current IP `profile`. Returns all non-system keyspaces in `reset`, snapshots per node in `nodes` and whether SSH is configured in `ssh`. |
| `POST /api/clean` | Supply the `profile` and the approved `reset` object unchanged as `confirm`. Deletes these keyspaces and all snapshots, then checks every node. |
| `POST /api/record` | Start a host recording with `duration` in seconds and the current IP profile. Managed mode uses the saved hosts. |
| `POST /api/cancel` | End a recording early or cancel the current job for the selected database and mode. |
| `POST /api/cluster/join` | Managed mode only. Supply the saved host's `name`, `ip` and explicit `confirm_join: true` after confirming the change. |
| `POST /api/plan` | Submit the profile and experiment settings. For Cassandra, use `execution_mode` of `time` (default), `operations`, `hybrid` `sweep`, `coverage` or `size_sweep` and optional `repetitions` (1–30). Operation-based and Hybrid modes require `operation_count`. Supply `sweep_rates` as an ascending array of 1–64 integer targets, where `0` means no limit and always runs last, or omit it for a single run at the maximum rate. Set `discover: true` before a run to list every non-system keyspace. The run deletes only confirmed names. Review the response’s `execution` plan and `reset.nodes` and `reset.keyspaces` with the operator. |
| `POST /api/test` | For Cassandra, send the same profile, experiment settings, `confirm_load: true` and the approved plan’s exact `reset` object as `confirm_reset`. When `execution.runs` exceeds one, send the operator-approved `execution` object unchanged as `confirm_series`. For `thread_mode: "automatic"` (default), include `confirm_calibration: true`. The optional `calibration` object uses five repeats. For `thread_mode: "manual"`, supply both `load_threads` and `threads` (benchmark) as integers from 1 to 4,096. The same fields serve as per-phase fallbacks on automatic timeout. For `cold_start: true`, also send the approved node IP list as `confirm_restart` and optional transient `sudo_passwords` keyed by IP. |
| `POST /api/calibrate` | Send fixed-topology experiment settings, `confirm_calibration: true` and a `calibration` object such as `{"mode":"standard","threads":[2,4,8],"seconds":30,"repeats":5,"timeout_minutes":60,"saturation_pct":3}`. Read trial rows and scores in the job's `calibration` field. |
| `GET /api/runs/<id>/trends` | Group samples by IP as arrays of seconds, CPU percent, RAM percent and RAM MiB. Optional `phase=before` or another phase name selects a phase-relative timeline. |
| `POST /api/runs/export` | Send a nonempty `ids` array of finished run IDs. Optional `phase`, `node` (IP) and `stat` (`typical` or `peak`) select comparison charts. Returns an XLSX workbook with all saved phases and hosts. |
| `GET /api/job` | Read `calibration_remaining_s` during the sweep, `progress`, the bounded YCSB `output` tail, `thread_settings`, phase, samples and run ID. |

The workload field accepts `A` through `F` or `custom`. Use the same settings for planning, standalone calibration and experiments. Custom percentages must sum to 100. The following example includes all five operation types.

```json
{
  "workload": "custom",
  "distribution": "latest",
  "mix": {"read": 35, "update": 20, "insert": 10, "scan": 10, "readmodifywrite": 25},
  "maxscanlength": 12
}
```

For experiments, calibrations and host recordings, `GET /api/job` includes a `timing` object with controller-side `elapsed_s`, estimated `remaining_s` and an explanatory `note`. Treat a null estimate as unknown. Only successful completion reports zero. The job clock is independent of the progress bar and calibration deadline.

During a sweep, `progress.trial_phase` and `progress.threads` identify the current sample. Use `calibration.selection` in the job response to distinguish measured counts from configured fallbacks after timeout.

Both calibration routes derive the record count from `mode` and the validated experiment size. Choose `fast`, `standard` or `research`. Durations default to 15, 30 and 60 seconds respectively. Research accepts 60–120 seconds. Fast and Standard accept 5–600. Use whole minutes from 1 to 10,080 for `timeout_minutes` and a percentage from 0.1 to 100 with at most one decimal place for `saturation_pct`. Requests from v0.9 clients with `records` and no mode retain their explicit sample size. See the [measurement protocol](measurements.md#thread-calibration).

A successful reconnection invalidates older profile identifiers. Refresh stale forms before starting a job. IP mode stores its configuration and dataset state in `labdata/engines/<key>/ip/`.

Review adapter code before registration. Validate names, paths, and command arguments, and keep credentials out of YCSB arguments and saved configuration fields. Operators can download the run metadata and process logs.

[Back to README](../README.md) · [Measurement protocol](measurements.md)

### Database detection over SSH

Register an optional read-only shell check in `provision.CHECKS` under the database key. The module supplies a constant `CHECK` and a `status(values)` formatter. Keep the check independent of Python and sudo, and return only the evidence needed for a status. See [Cassandra detection](../dbmetron/adapters/cassandra_check.py). Missing database software must never enter the monitoring package plan.

Node mutations require `confirm: true`, consume the reviewed node token, and return a refreshed row after a successful operation. Any optional `sudo_password` applies only to the current request. The controller locks mutations during a job. Cassandra operations live in `adapters/cassandra_admin.py` and the fixed remote helper `adapters/node_agent.py`. The latter runs under the host's isolated system Python without installing a persistent agent.

### Volume experiment API

Use `execution_mode="coverage"` with `workload="C"`, integer `gb`, `dataset_passes` (1–30), `access_order` (`random` or `sequential`) and `coverage_seed` (0–2,147,483,647). For `size_sweep`, include `dataset_sizes` and choose `size_protocol` of `coverage` (default) or `time`. Preview settings with `POST /api/plan`. Obtain operator approval and echo the complete returned `execution` as `confirm_series` for multi-run plans. All existing reset, calibration and restart checks apply.

Use `phase=load` for inserts and `phase=before` for the baseline. Add `detail=all` to the trends endpoint for the host column list, extended samples and YCSB traces. Series points have a `gb` or `target` coordinate according to `study.axis`, with Load statistics under `load` and Run statistics under `metrics`.

### Cassandra monitoring lifecycle

`research.configure` validates the boolean `strict_research` option for both planning and execution. Each Cassandra trial calls `validation.check` before any reset. The preflight uses `provision.verify` with the same SSH transport, Java class and paired counters as the experiment. Keep Cassandra table naming and JMX identities specific to this engine. Future adapters should define their own readiness criteria and storage scope.

Node maintenance operations are separate from the trial pipeline. The controller binds `jmx_plan`, `jmx_apply` and `jmx_restore` to a reviewed SSH target. Only a revision and a validated backup ID can select file changes. The node agent owns the path and transformation. No experiment invokes the repair functions.
