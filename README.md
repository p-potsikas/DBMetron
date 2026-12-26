# DBMetron

**Unified Database Benchmarking and Resource Profiling**

DBMetron runs YCSB workloads against a database cluster and records throughput, latency, and errors alongside CPU, memory, and network usage on each host. It helps you investigate questions such as *What happens to read p99 and network traffic when a new node joins the cluster?*

**Version 0.2.1** supports **Apache Cassandra 5.0.x**. Install DBMetron once on a controller, enter your nodes' IPv4 addresses, and run experiments from a browser. The controller generates the load and saves the results, so you can close the browser during a run.

[Quick start](#quick-start) · [Architecture](#architecture) · [Requirements](#requirements) · [Host monitoring](#host-monitoring) · [First experiment](#first-experiment) · [Results](#results) · [Docker lab](#docker-lab) · [Troubleshooting](#troubleshooting)

> [!IMPORTANT]
> Use a dedicated test cluster on a private network. This release expects Cassandra connections without CQL authentication or TLS. The dashboard has no login and listens on the controller's loopback interface. Keep it there and use an SSH tunnel for remote access.

## Quick start

If Cassandra is already running, choose **Connect by IP**. You can measure throughput, errors, and latency without Docker or SSH access to the database nodes.

1. Download and extract the repository or release archive. Open a terminal in the directory containing `setup-controller.sh` on an Ubuntu 24.04 controller.
2. Install the dependencies and start the dashboard.

   ```bash
   chmod +x setup-controller.sh run.sh
   ./setup-controller.sh
   ./run.sh
   ```

3. Open [http://127.0.0.1:8080/#setup](http://127.0.0.1:8080/#setup) on the controller. For a separate workstation, follow [Remote access](#remote-access).
4. In **01 · Infrastructure**, select **Connect by IP**, enter one IPv4 address per line, and set the shared **CQL port** (default `9042`). Replace these examples with your own addresses.

   ```text
   192.168.1.101
   192.168.1.102
   192.168.1.103
   ```

5. For a first connection test, leave SSH monitoring off and click **Check and connect**. Verify the cluster name, IPs, Cassandra versions, and datacenters in the returned table.
6. Click **Configure experiment** to set up your [first experiment](#first-experiment). To record resource usage, enable [host monitoring](#host-monitoring) first.

The connection check verifies that each IP reaches a distinct member of the same cluster. It saves the profile only after all checks pass. The first benchmark load is a separate step that requires confirmation.

## Architecture

```mermaid
flowchart TD
    UI["Operator browser"] -->|HTTP over loopback or SSH tunnel| API
    subgraph Controller["DBMetron controller"]
        API["Flask dashboard and API"] --> Run["Experiment runner"]
        Run --> Load["YCSB workload"]
        Run --> Probe["Resource collector"]
        Run --> Store["Run history and exports"]
    end
    subgraph Cluster["Cassandra cluster"]
        DB["Cassandra nodes"]
        OS["Linux hosts"]
    end
    Load -->|CQL| DB
    Probe -.->|SSH when enabled| OS
    Run -->|CQL checks and schema setup in IP mode| DB
```

The controller runs one job at a time. YCSB measures requests from the controller's network location. The optional collector reads Linux counters over one SSH connection per node. It runs a short Python probe on demand, so the nodes need no permanent DBMetron agent.

### Choose a connection mode

| Capability | Existing cluster · IP mode | Managed lab · Docker mode |
| --- | --- | --- |
| Starting point | Running Cassandra cluster | Dedicated Linux hosts |
| Node access | CQL, plus optional SSH | SSH with Docker access and CQL |
| Resource measurements | Host CPU, RAM, and network with SSH | Host metrics and available cgroup v2 container metrics |
| Cluster operations | Fixed topology | Start, stop, add, remove, and wipe |
| Fresh data load | Creates a separate `dbmetron_<id>` keyspace | Replaces the `ycsb` keyspace and attempts to clear its snapshots |

The modes keep separate configurations and share one run history. The [Docker lab](#docker-lab) instructions cover managed clusters and topology changes.

## Requirements

| Component | What you need |
| --- | --- |
| Controller | Ubuntu 24.04 for the supplied installer, Bash, `sudo`, internet access during setup, and a writable project directory |
| Runtime | Python 3.10+, Java 17, Flask, the Python Cassandra driver, and the YCSB 0.17.0 Cassandra binding |
| Existing cluster | Cassandra 5.0.x, a single datacenter for the benchmark's `SimpleStrategy` keyspace, and permission to create a keyspace and table, insert, read, and update rows |
| Host monitoring | Linux, Python 3, `iproute2`, and SSH key access from the controller to each node |
| Operator | A modern browser and, for remote access, an SSH client |

The installer creates a Python virtual environment, installs the versions in [requirements.txt](requirements.txt), downloads the YCSB binding, verifies its SHA-256 checksum, and checks that the Java binding is available.

**Capacity planning.** For a small trial, a controller with 4 CPU cores and 8 GiB of RAM is a suggested starting point. YCSB runs with a maximum Java heap of 4 GiB. Leave room for JVM overhead, Python, and the operating system. For repeatable measurements, use a separate controller and one database node per host. Watch the controller's CPU and network during load tests so you can identify a saturated load generator.

### Network access

| Source | Destination | Default TCP port | Purpose |
| --- | --- | --- | --- |
| Controller | Each Cassandra node | `9042` | CQL checks and workload traffic |
| Controller | Each Linux node | `22` | Optional host monitoring or Docker management |
| Remote workstation | Controller | `22` | Dashboard tunnel |
| Local browser or tunnel | Controller loopback | `8080` | Dashboard and HTTP API |

List all nodes you want to monitor. The Cassandra driver can discover peers beyond the supplied contact points. The controller must be able to reach the addresses Cassandra advertises. Nodes also need working internode connectivity.

### Remote access

Keep `./run.sh` running on the controller. If you start it in a remote shell, use a persistent terminal session such as `tmux` to keep the process alive after disconnecting.

On your workstation, replace `lab` and `192.168.1.100` with the controller's SSH account and IP address.

```bash
ssh -N -L 8080:127.0.0.1:8080 lab@192.168.1.100
```

Leave the tunnel open and visit [http://127.0.0.1:8080](http://127.0.0.1:8080) on the workstation. Closing the tunnel disconnects the dashboard. The benchmark continues as long as the controller process stays alive.

## Host monitoring

Skip this section for a CQL-only benchmark. In IP mode, use the same SSH username on every monitored node.

**On each Ubuntu database host**, install any missing prerequisites and start the SSH service.

```bash
sudo apt-get update
sudo apt-get install -y openssh-server python3 iproute2
sudo systemctl enable --now ssh
```

**On the controller**, run the installer with SSH support. You can use this option during the initial installation. It installs the SSH client and offers to create an Ed25519 key if the default key pair is absent.

```bash
./setup-controller.sh --ssh
```

For each node, verify its host key on first connection, install the controller's public key if needed, and test noninteractive access. Replace the sample account and addresses before running these commands.

```bash
for ip in 192.168.1.101 192.168.1.102 192.168.1.103; do
  ssh-copy-id "lab@$ip"
  ssh -o BatchMode=yes "lab@$ip" 'python3 --version && ip -o -4 addr show'
done
```

If your key has a passphrase, load it into an SSH agent available to the process running DBMetron. Start the dashboard with `./run.sh` if needed.

Return to **01 · Infrastructure** (`#setup`), select **Monitor CPU, RAM, and network usage over SSH**, enter the **Shared SSH username**, and click **Check and connect** again. DBMetron tests a resource sample from every listed host. Confirm that each row shows `SSH`.

## First experiment

Open [02 · Experiment](http://127.0.0.1:8080/#experiment). These settings provide a short functional check. Allow extra time for the initial data load and startup.

| Setting | Suggested value |
| --- | --- |
| Logical dataset | 1 GB · 1,000,000 records |
| Workload | B · 95% reads and 5% updates |
| Request distribution | Uniform |
| Load threads / benchmark threads | 16 / 8 |
| Target throughput | 250 operations/s |
| Replication factor / consistency | 1 / ONE |
| Compression | Off |
| Warmup / measurement | 10 s / 30 s |
| Topology change | None |

1. Check the target nodes, storage estimate, and whether DBMetron plans to load or reuse data.
2. Click **Run experiment**. Confirm the new load when prompted.
3. In [03 · Monitor](http://127.0.0.1:8080/#monitor), follow the phase log, throughput, read and update p99, errors, and available host samples.
4. In [04 · Results](http://127.0.0.1:8080/#results), expand the run. Check the error count and monitoring warnings before downloading the files.

### Workloads and data reuse

| YCSB workload | Reads | Updates | Useful for |
| --- | ---: | ---: | --- |
| A | 50% | 50% | A balanced read and update workload |
| B | 95% | 5% | Read-heavy traffic with occasional updates |
| C | 100% | 0% | Read-only traffic after loading |

Choose uniform or Zipfian key selection. Cassandra settings include replication factor, consistency (`ONE`, `QUORUM`, or `ALL`), and optional LZ4 compression. Each record contains ten 100-byte fields. Keys, metadata, replication, compaction, and compression affect actual disk usage.

In IP mode, a fresh load creates a new keyspace named `dbmetron_<id>`. Even workload C needs an initial insert phase. DBMetron can reuse the last successful dataset when node identities, logical size, replication factor, and compression match. Reuse preserves updates made by earlier runs.

> [!WARNING]
> Test keyspaces remain on the cluster after a run, including failed or cancelled loads. Check `test.keyspace` in the run's `run.json` before manually removing an unused test keyspace. If you removed the current dataset outside DBMetron, select **Load a fresh dataset** for the next run.

## Results

The controller saves each run under `labdata/runs/<run_id>/` by default. The dashboard also provides individual downloads.

| File | Contents |
| --- | --- |
| `run.json` | Configuration, node identities, software version, timestamps, phase events, summaries, warnings, and completion status |
| `series.csv` | One row per YCSB reporting interval for the entire workload |
| `resources.csv` | One row per monitored host and sample interval, present when host monitoring runs |
| `ycsb.log` | Raw YCSB output from the measurement process |
| `load.log` | Raw output from a fresh dataset load |

A cancelled or failed run may contain partial files. Before sharing results, review the exports for IP addresses, usernames, and local paths.

<details>
<summary>Print the latest run summary from a terminal</summary>

Run this from the repository root on the controller. If you use a custom data directory, set `DBMETRON_DATA` in the same shell.

```bash
python3 - <<'PY'
import json
import os
from pathlib import Path

runs = Path(os.environ.get("DBMETRON_DATA") or "labdata") / "runs"
latest = max(runs.glob("*/run.json"), key=lambda f: f.stat().st_mtime, default=None)
if latest is None:
    raise SystemExit("No runs found")

run = json.loads(latest.read_text(encoding="utf-8"))
result = run.get("result", {})
print(latest.parent.name, run.get("status"), "complete =", run.get("complete"))
for phase, stats in result.get("phases", {}).items():
    print(phase, "mean ops/s =", stats.get("ops_mean"), "errors =", stats.get("errors"))
    print("  Median interval read p99 (ms) =", stats.get("read_p99_median_ms", "N/A"))
print("Monitoring warnings =", result.get("monitor_warnings", {}))
PY
```

</details>

### How to interpret the measurements

- **Timing.** YCSB reports every five seconds. The collector samples at approximately the same interval and at phase changes. Both CSVs use `elapsed_s` relative to the controller's measurement start. Align samples by time and phase, since the files can have different row counts.
- **Phases.** Startup and optional warmup precede `before`, the main measurement for a fixed cluster. Managed changes add `transition` and optionally `after`. The workload summary excludes startup and warmup. A reporting window belongs to the phase active when it arrives. Inspect `boundary=1` for windows that may span a topology change.
- **Latency.** A positive target uses the scheduled start of each operation (`intended`). A target of zero runs without a rate cap and uses the actual start (`observed`). Compare runs with the same latency definition.
- **Percentiles.** `series.csv` records available read and update latency statistics in milliseconds, including p90, p99, p99.9, and p99.99. The phase summary reports the median and maximum of interval p99 values. **Neither value is a whole-run p99.** A missing percentile means no value was available for that operation and interval.
- **Host scope.** CPU and RAM cover the entire host. RX and TX include all traffic on the interface associated with the configured IP. Network rates are in Mbit/s and RAM is in MiB. Resource means are weighted by sample duration.
- **Run quality.** Check `complete`, `result.phases.before.errors`, and `result.monitor_warnings` together. An experiment can finish with operation errors or gaps in resource sampling.

See the [measurement protocol](docs/measurements.md) for formulas, phase boundaries, and sampling details.

For research comparisons, hold the controller location, dataset policy, workload, distribution, concurrency, target rate, topology, replication, consistency, and warmup constant unless one is the variable under study. Repeat each condition and retain the raw files.

## Docker lab

Use this mode when DBMetron should create and manage Cassandra containers on dedicated hosts. **Skip the node setup script for an existing Cassandra deployment.**

> [!WARNING]
> The node installer grants Docker group membership, enables services, disables swap until reboot, and sets `vm.max_map_count=1048575`. Managed startup can replace a container named `cassbench`. A fresh benchmark load drops the `ycsb` keyspace and attempts to clear its snapshots. Wiping a node permanently deletes the contents of its `<data_dir>/cassbench` directory.

1. On each dedicated Ubuntu host, verify the intended storage mount. Copy `setup-node.sh` to that host and run it as the account that will manage Docker. Substitute your actual data directory for `/data`.

   ```bash
   chmod +x setup-node.sh
   ./setup-node.sh /data
   findmnt -T /data
   ```

2. Sign out and back in for Docker group membership to take effect. On the controller, complete [SSH setup](#host-monitoring) and verify access to Docker on every host.

   ```bash
   ssh -o BatchMode=yes lab@192.168.1.101 'docker version && python3 --version'
   ```

3. In **01 · Infrastructure**, select **Manage with Docker**. Use **Add node** or **Add multiple IP addresses**. Enter the SSH usernames, data directories, CPU sets, memory limits, and JVM heap sizes. Set each heap below its container memory limit. The first node is the seed.
4. Click **Save**, then **Check all nodes**. Review disk, clock, and memory warnings. Set **Initial node count** and click **Start**. Verify that every expected node reports `UN` (Up/Normal) in the status view.
5. Run a fixed-topology baseline using the [first experiment](#first-experiment) settings before testing a change.

### Topology changes under load

- **Add one node.** Register an extra host with an empty `cassbench` data directory. Leave it out of the initial node count. In **Experiment**, set **Topology change** to **Add a node** and choose the **Target node**. DBMetron pulls the image before measurement and starts the node during the transition.
- **Remove one node.** Choose **Remove a node** and select an active non-seed node. Ensure the remaining nodes can satisfy the replication requirements of all keyspaces. DBMetron requests a normal Cassandra decommission.
- **Compare phases.** Set a positive post-change duration to collect `after` samples. Compare them with `before` and inspect `transition_seconds` in `run.json`. Transition traffic uses the joining host's RX or the leaving host's TX and includes other traffic on that interface.

Stopping a managed cluster preserves its data. Cancelling an experiment can leave a remote bootstrap or decommission in progress. Check the actual cluster state before retrying.

## Configuration

Set environment variables in the shell that starts `./run.sh`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DBMETRON_DATA` | `labdata` | Configuration, state, and run history |
| `DBMETRON_PORT` | `8080` | Loopback dashboard port |
| `DBMETRON_SSH` | `ssh` | SSH executable |
| `YCSB_HOME` | `ycsb` | YCSB installation directory |
| `DBMETRON_YCSB_DB` | `site.ycsb.db.CassandraCQLClient` | Cassandra binding class |

For example, to store results on a dedicated volume and use a different local port, start the controller with the following command.

```bash
DBMETRON_DATA=/mnt/benchmarks/dbmetron DBMETRON_PORT=8081 ./run.sh
```

The controller account needs write access to the selected directory. Use the same port in your browser and update the tunnel destination if applicable.

<details>
<summary>Migrating from cassandra-lab</summary>

Stop the previous controller and back up the entire `labdata` directory. Point `DBMETRON_DATA` at that directory and open Docker mode. Keep the existing cluster name, node addresses, and data directories unchanged. Verify cluster status before restarting containers. DBMetron retains the `cassbench` container name and data subdirectory.

The legacy `setup-client.sh` runs the controller installer with SSH support. Legacy environment variables `LAB_DATA`, `LAB_PORT`, `LAB_SSH`, and `LAB_YCSB_DB` are also recognized.

</details>

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| Dashboard unreachable | Verify that `./run.sh` is still running. On the controller, run `curl -fsS http://127.0.0.1:8080/api/engines`. For remote use, check the tunnel and local port. |
| Connection check fails | Check the shared CQL port, advertised IPv4 addresses, cluster membership, and authentication and TLS requirements. Two addresses for the same host ID are rejected. |
| Profile changed in another browser | Reload the dashboard, recheck the selected IPs, and review the plan before starting the run. |
| Missing CPU or network samples | Check `measurement.host_monitoring`, SSH batch access, Python 3, `iproute2`, and whether the supplied IP belongs to a local interface on the node. |
| Load fails or a reused table is missing | Inspect `load.log` or `ycsb.log`, check free space, and verify the recorded keyspace. Request a fresh load if needed. |
| Throughput stays below target | Inspect operation errors and controller CPU and network use before attributing the limit to Cassandra. |

## Development

The offline test suite uses Python and the project dependencies. It runs without a live cluster, Docker, SSH connections, or YCSB.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

The [experiment runner](dbmetron/experiment.py) coordinates phases and exports. The [YCSB module](dbmetron/workloads/ycsb.py) defines the shared workload and parses latency reports. The [collector](dbmetron/metrics.py) computes host measurements independently of the database.

Follow the [adapter development guide](docs/adapters.md) to add a database. Implement the [adapter contract](dbmetron/adapters/base.py), provide its YCSB binding, and register it in the [adapter registry](dbmetron/adapters/__init__.py). Use [Cassandra IP mode](dbmetron/adapters/cassandra_ip.py) as the example for connecting to an existing deployment. Keep database-specific schema and lifecycle operations in the adapter so new engines share the same measurement logic.
