# DBMetron

**Unified Database Benchmarking and Resource Profiling**

DBMetron runs YCSB workloads against a database cluster and records throughput, latency, and errors alongside CPU, memory, and network usage on each host. It helps you investigate questions such as *What happens to read p99 and network traffic when a new node joins the cluster?*

**Version 0.25.0** supports **Apache Cassandra 5.0.x**. Install DBMetron once on a controller, enter your nodes' IPv4 addresses, and run experiments from a browser. The controller generates the load and saves the results, so you can close the browser during a run.

[Quick start](#quick-start) · [Record without a workload](#record-without-a-workload) · [Architecture](#architecture) · [Requirements](#requirements) · [SSH setup](#host-monitoring) · [Bottleneck analysis](#performance-and-node-activity) · [Live JMX](#live-jmx-charts) · [Strict Research Mode](#strict-research-mode) · [Node administration](#node-administration) · [Hardware inventory](#hardware-inventory) · [First experiment](#first-experiment) · [Execution modes](#execution-modes-and-throughput-sweeps) · [Dataset size sweep](#automatic-dataset-size-sweep) · [Thread calibration](#automatic-thread-calibration) · [Results](#results) · [Docker lab](#docker-lab) · [Troubleshooting](#troubleshooting)

> [!IMPORTANT]
> Use a dedicated test cluster on a private network. This release expects Cassandra connections without CQL authentication or TLS. The dashboard has no login and listens on the controller's loopback interface. Keep it there and use an SSH tunnel for remote access.

## Quick start

Choose **one** installer on the computer that will generate the load. Leave the database nodes untouched during controller setup.

| Platform | Download | First launch |
| --- | --- | --- |
| macOS · Apple silicon or Intel | [DBMetron-Installer.dmg](https://github.com/p-potsikas/DBMetron/raw/main/downloads/DBMetron-Installer.dmg) | Mount the disk image and open **DBMetron Installer.app**. |
| Ubuntu · amd64 or arm64 | [dbmetron-installer_0.25.0_all.deb](https://github.com/p-potsikas/DBMetron/raw/main/downloads/dbmetron-installer_0.25.0_all.deb) | Install the local package with App Center or APT, then open **DBMetron Installer** from Applications. |

Compare the download with [SHA256SUMS](downloads/SHA256SUMS) using `shasum -a 256 DBMetron-Installer.dmg` on macOS or `sha256sum dbmetron-installer_0.25.0_all.deb` on Ubuntu. The macOS application is unsigned and has not been notarized. If macOS blocks it, use the [source instructions](#install-from-source) below.

For an Ubuntu terminal installation, run these commands from the download directory. Only the package installation needs administrator privileges.

```bash
sudo apt install ./dbmetron-installer_0.25.0_all.deb
dbmetron-installer
```

### Follow the web wizard

1. **System** opens in your browser using a private setup link on `127.0.0.1:9090`. Approve the initial private Python download if prompted. Review the OS, processor architecture, logical CPUs, RAM, free disk space and software checks.
2. **Configuration** lets you choose **Connect by IP**, **Connect by IP with SSH monitoring**, or **Manage with Docker**. For a first test against an existing cluster, choose **Connect by IP**. Review the downloads and storage paths.
3. **Install** starts when you select **Install DBMetron**. Watch the progress log while setup prepares the controller and verifies the Cassandra binding. Keep the installer and any terminal it opened running.
4. **Launch DBMetron** opens the [dashboard](http://127.0.0.1:8080/#setup) on the controller. For a separate workstation, follow [Remote access](#remote-access).
5. In **Choose a database**, select **Apache Cassandra**. The dashboard loads its connection modes, CQL settings, identity checks and experiment controls. Use the database button in the header to reopen the chooser. A running job reopens directly in its own database and mode.

Choose **System**, **Light** or **Dark** in the theme menu. System follows the operating system. Your browser saves the choice separately for the installation wizard and the dashboard when they use different ports.

Apache Cassandra is the only registered database in v0.25.0. The [adapter guide](docs/adapters.md) explains how to add more engines.

### Connect to Cassandra

1. In **01 · Infrastructure**, select **Connect by IP**. Enter the first IPv4 address and click **Add node** for each additional member. Alternatively, expand **Add multiple IP addresses**, paste your addresses and select **Add to list**. Set the shared **CQL port** (default `9042`).

   ```text
   192.168.1.101
   192.168.1.102
   192.168.1.103
   ```

2. For a host check, enter the Linux username and SSH password in **Node 1** and click **Check node**. See [host monitoring](#host-monitoring) for key access and optional package installation. If the table reports **Not detected**, see [Node administration](#node-administration) to install a new standalone instance. For a CQL-only test, leave SSH monitoring off. Click **Check and connect**. Verify the cluster name, IPs, Cassandra versions, and datacenters in the returned table.
3. Click **Configure experiment** to set up your [first experiment](#first-experiment). To record resource usage, enable [host monitoring](#host-monitoring) first.

The × button removes an address from the list. Use **Check and connect** to apply any edits. This mode registers existing members for measurement. The separate, optional node administration actions can install, configure and restart a single instance. To grow a managed cluster, see [Join a node without YCSB](#join-a-node-without-ycsb).

The connection check verifies that each IP reaches a distinct member of the same cluster. It saves the profile only after all checks pass. The first benchmark load is a separate step that requires confirmation.

### Install from source

On macOS or Ubuntu, open Terminal in the extracted project directory. Run the wizard as your own account. The same script works from an existing checkout after updating it to v0.25.0.

```bash
bash install.sh
```

The launcher looks for Python 3.10–3.13 with venv and ensurepip. If needed, it asks before downloading a checksum-verified private Python 3.12.16 build from Astral. Setup uses a private virtual environment. It checks the pinned Python dependencies, Java 17 and the YCSB Cassandra binding before deciding which components to install. It can download Eclipse Temurin 17 and YCSB without changing the system Java installation.

### Upgrade from v0.3.0 through v0.24.0

Finish active runs and stop the previous controller. If you installed from the GitHub checkout on your Mac, use Terminal.

```bash
cd ~/Projects/DBMetron &&
git pull --ff-only origin main &&
bash install.sh
```

Choose **Update installation** to activate the new controller. Verify the saved data path before continuing. A Git pull alone updates the checkout and leaves the installed version unchanged. The running version is shown next to the DBMetron name at the top of the dashboard.

### Start again, update or repair

- **macOS** — Open `~/Applications/DBMetron.app`.
- **Ubuntu** — Open **DBMetron** in Applications or run `dbmetron-installer --launch` after installing the package.
- **Source** — Run `bash install.sh --launch`. Add `--no-browser` for terminal-only use. The original Ubuntu 24.04 scripts `./setup-controller.sh` and `./run.sh` remain available for an in-place installation.
- **Update or repair** — Finish active experiments and stop the old controller. Open the installer again. Use **Rescan**, review the plan, then select **Update installation** or **Repair installation**. An unsuccessful dependency check leaves the previous version active.

The wizard stores the controller in `~/Library/Application Support/DBMetron` on macOS or `~/.local/share/dbmetron` on Ubuntu. By default, the `labdata` folder there holds configuration and results. The `current` link points to a verified installation. Earlier directories can supply reusable dependencies, so keep them in place.

**Upgrading from v0.2.1** — Back up the existing `labdata` folder. Running the wizard from that checkout detects its local data on first setup. When using a separate checkout or the Ubuntu package, specify the original folder explicitly. For example, on a Mac with the updated checkout under Projects, use the following commands.

```bash
cd ~/Projects/DBMetron
DBMETRON_DATA="$PWD/labdata" bash install.sh
```

Confirm the **Data** path before installing. The wizard remembers this location and uses the files in place. Keep any external data or YCSB directories available.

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

The controller runs one job at a time. Standalone recordings and managed joins use the resource collector without starting YCSB. YCSB measures requests from the controller's network location. The optional collector reads Linux counters over one SSH connection per node. It runs a short Python probe on demand, so the nodes need no permanent DBMetron agent.

### Choose a connection mode

| Capability | Existing cluster · IP mode | Managed lab · Docker mode |
| --- | --- | --- |
| Starting point | Running Cassandra cluster | Dedicated Linux hosts |
| Node access | CQL, plus optional SSH | SSH with Docker access and CQL |
| Resource measurements | Host CPU, RAM, and network with SSH | Host metrics and available cgroup v2 container metrics |
| Cluster operations | Fixed topology | Start, stop, add, remove, and wipe |
| Fresh data load | Deletes all non-system keyspaces and snapshots after confirmation, then creates a new `dbmetron_<id>` keyspace | Deletes all non-system keyspaces and snapshots after confirmation, then creates `ycsb` |

The modes keep separate configurations and share one run history. The [Docker lab](#docker-lab) instructions cover managed clusters and topology changes.

## Requirements

| Component | What you need |
| --- | --- |
| Controller | macOS or Ubuntu, Bash, curl, tar, trusted CA certificates, internet access to GitHub and PyPI for downloads, and a writable home directory |
| Runtime | Python 3.10–3.13 for the web wizard, Java 17, Flask, Paramiko, PyYAML, XlsxWriter, psutil, the Python Cassandra driver, and the YCSB 0.17.0 Cassandra binding |
| Existing cluster | Cassandra 5.0.x, a single datacenter for the benchmark's `SimpleStrategy` keyspace, and permission to inspect schema, create and drop benchmark keyspaces and tables, insert, read, and update rows |
| Host monitoring | Linux, Python 3, `iproute2`, and SSH access by key or password from the controller to each node |
| Operator | A modern browser and, for remote access, an SSH client |

The [wizard](installer/server.py) runs on the Python standard library. It accepts a fixed set of installation profiles over loopback and checks the browser origin and session token. The [installer](installer/core.py) verifies the Python versions in [requirements.txt](requirements.txt) and SHA-256 checksums for downloaded Java and YCSB archives. The dashboard starts after the setup server closes. Docker is needed only on managed remote hosts.

**Capacity planning.** For a small trial, a controller with 4 CPU cores and 8 GiB of RAM is a suggested starting point. YCSB runs with a maximum Java heap of 4 GiB. Leave room for JVM overhead, Python, and the operating system. For repeatable measurements, use a separate controller and one database node per host. Watch the controller's CPU and network during load tests so you can identify a saturated load generator.

### Network access

| Source | Destination | Default TCP port | Purpose |
| --- | --- | --- | --- |
| Controller | Each Cassandra node | `9042` | CQL checks and workload traffic |
| Controller | Each Linux node | `22` | Optional host monitoring or Docker management |
| Remote workstation | Controller | `22` | Dashboard tunnel |
| Local browser or tunnel | Controller loopback | `9090` | Temporary installation wizard |
| Local browser or tunnel | Controller loopback | `8080` | Dashboard and HTTP API |

List all nodes you want to monitor. The Cassandra driver can discover peers beyond the supplied contact points. The controller must be able to reach the addresses Cassandra advertises. Nodes also need working internode connectivity.

### Remote access

For a headless installation, run `dbmetron-installer --no-browser` or `bash install.sh --no-browser` on the controller. Keep the terminal open. From a separate workstation, forward both ports.

```bash
ssh -N -L 9090:127.0.0.1:9090 -L 8080:127.0.0.1:8080 lab@192.168.1.100
```

Use the **complete private link** printed on the controller, including its fragment. Keep it private. The wizard expires after 30 minutes of inactivity outside installation. Use `--port 9091` for a busy setup port and adjust the tunnel accordingly.

After setup only the dashboard port needs forwarding. A persistent terminal session such as `tmux` can keep the controller alive after an SSH disconnect.

On your workstation, replace `lab` and `192.168.1.100` with the controller's SSH account and IP address.

```bash
ssh -N -L 8080:127.0.0.1:8080 lab@192.168.1.100
```

Leave the tunnel open and visit [http://127.0.0.1:8080](http://127.0.0.1:8080) on the workstation. Closing the tunnel disconnects the dashboard. The benchmark continues as long as the controller process stays alive.

## Node administration

Select **Apache Cassandra → Infrastructure → Connect by IP**. Enter the node address, Linux username and SSH password or use an SSH key. Click **Check node**. Each row has its own **Actions** column. Check the IP before choosing an action. You can use them before a CQL profile exists.

| Action | What it does |
| --- | --- |
| **Info** | Reads the current hostname, operating system, Cassandra status, monitoring dependencies, CPU, RAM, disks, network interface, virtualization and clock synchronization. Basic information remains visible if hardware collection fails. |
| **Install Cassandra** | Appears for **Not detected** in IP mode. Installs a new standalone Apache Cassandra 5.0.9 node after you choose a method and confirm the IP. |
| **JVM heap** | Reads and edits only the node's Xms and Xmx options. Includes a dedicated backup and restore action. |
| **Settings** | Opens quick numeric settings, the full YAML editor, JVM heap controls and backups for this node. |
| **Restart** | Restarts only the detected service or container after a separate confirmation. The controller checks `nodetool statusbinary` afterwards. |

### Install a standalone instance

Use a dedicated Linux test host with SSH, Python 3.10 or later at `/usr/bin/python3`, available storage and outbound HTTPS. Prepare the [monitoring dependencies](#check-and-install-monitoring-dependencies) first if Python is missing. Installation uses port 9042 and a 1 GiB JVM heap. Each IP gets an independent database. For multi-node deployment, use the [managed Docker lab](#docker-lab).

1. Choose **Install Cassandra** on the desired row.
2. Select **Ubuntu · systemd service** or **Docker · official Cassandra image**.
3. For a controller on another machine, select **Allow CQL** only on an isolated private network. This exposes unauthenticated, unencrypted CQL on the selected private IP at port 9042. Restrict network access to trusted lab hosts. The default binds CQL to loopback, so only clients on that host can connect. DBMetron leaves firewall rules unchanged.
4. Enter the Linux account's sudo password if needed. Review the method and address, confirm once, and keep the dashboard open. The installer refuses recognized existing installations, data paths, conflicting volumes or a busy port.
5. Check the returned startup result. Choose **Check and connect** to verify access from the controller with the appropriate CQL port. Each change uses a single-use node token. Run **Check node** again after an error or if the ten-minute review expires.

| Method | Changes on the selected host |
| --- | --- |
| Ubuntu with systemd | Verifies the pinned [Apache archive checksum](https://downloads.apache.org/cassandra/5.0.9/apache-cassandra-5.0.9-bin.tar.gz.sha512), installs OpenJDK 17 from APT if missing, creates the `dbmetron-cass` account and enables `cassandra.service`. Software lives under `/opt/dbmetron-cassandra`, configuration under `/etc/cassandra`, data under `/var/lib/cassandra` and logs under `/var/log/cassandra`. |
| Docker | Uses the local Docker socket and the official `docker.io/library/cassandra:5.0.9` image. Creates `dbmetron-cassandra` with named volumes `dbmetron-cassandra-data` and `dbmetron-cassandra-conf`. If Docker is missing on Ubuntu, separately approve installation of `docker.io` and its CLI and startup of the daemon. DBMetron does not grant Docker group membership. |

If startup fails, inspect `systemctl status cassandra.service` or `docker logs dbmetron-cassandra` on the node. A failed operation can leave packages, files, volumes or a service in place. Review these before retrying. An inaccessible Docker daemon can prevent reliable detection. Check permissions on that host before proceeding.

### Tune or restart one node

1. Open **Actions → Settings** on the target row. Use the quick editor for common numeric settings such as read concurrency or compaction throughput.
2. Select **Full YAML, JVM heap & backups** for the complete `/etc/cassandra/cassandra.yaml`. The file can contain secrets. Only open it in a trusted browser session. Supply sudo credentials if the node requires them.
3. Edit the YAML in place. To set the JVM heap, clear **Use the deployment defaults** and enter initial (`-Xms`) and maximum (`-Xmx`) sizes in MiB. Selecting defaults removes explicit heap sizes from `/etc/cassandra/jvm-server.options`. Leave memory for the OS and off-heap data. Check service and container overrides.
4. Choose **Save configuration** and confirm the IP. DBMetron checks YAML syntax, duplicate keys, cluster name and common ports, and checks whether the files have changed since they were opened. Cassandra can still reject unsupported options or incompatible values.
5. Check cluster health and replication. Select **Restart** separately to apply the change. The node will temporarily stop serving requests. Wait for CQL and cluster health to recover before moving to another node. Reconnect if addresses or ports changed.

**Recovery.** Open **Settings → Full YAML, JVM heap & backups → Restore a backup**. Choose a timestamp and confirm **Restore selected backup**. Restart the node separately. Full saves and restores create timestamped `.dbmetron-*.bak` files next to both configuration files on that node. Restore recovers YAML and heap sizes while retaining unrelated JVM flags. Quick edits and older YAML-only backups leave the heap unchanged. These backups do not contain database records.

Docker editing requires one identifiable Cassandra container with writable configuration files. A stopped standalone container installed by DBMetron can use its named configuration volume for recovery. Keep external copies before replacing containers. If recovery is unavailable, restore the files directly on the host with their original ownership and permissions and inspect the startup logs. Finish or cancel active jobs before making changes.

## Host monitoring

Skip this section for a CQL-only benchmark. Enter each Linux account next to its IP or set a shared SSH username. The same account runs sudo for any approved package installation.

### Additional metrics during Load and Run

The Linux probe reads whole-device disk counters and collects CPU, RAM and network data over SSH. During Cassandra benchmarks, it also attempts to read local JMX on loopback port 7199 using a temporary Java class on each host or inside the managed container. That helper needs Java 17 or newer, `sh`, `base64` and a writable private temporary directory. It exits after each phase session. No permanent service is installed. No JMX port needs to be exposed externally.

If local JMX is restricted, keep the access policy in place. DBMetron leaves unavailable fields blank and identifies missing instrumentation in Results. CQL-only operation still records YCSB metrics. **Verify all metrics** checks both Linux and Cassandra using the same sampler as the benchmark.

### Performance and node activity

Open **Monitor → Cassandra JMX by node → Performance and node activity**. Choose **Load** or **Run · Baseline**, a node and a p99 operation. The shared time axis lines up YCSB throughput and operation-specific interval p99 with collection time, pending and completed compactions, compacted MiB, heap usage, host CPU, disk activity and link usage where available. Each track keeps its own units. Move the pointer, tap the chart or focus it and use the arrow keys to inspect a time interval.

**Automatic bottleneck analysis** screens every sampled node. Shaded intervals flag slowdowns. Expand **Evidence and thresholds** to compare how often each signal appeared during slow and reference intervals. Select a different p99 operation to check mixed workloads. The live view uses the latest 120 intervals per source. **Results** analyzes the full saved phase, including older runs with suitable CSV data. **Compare** lets you switch between selected experiments in the diagnostic view. The Excel **Bottleneck evidence** sheet lists the per-operation counts, thresholds, percentage-point differences and candidate signals.

A candidate means a signal occurred disproportionately often during slow intervals. The YCSB series describes the whole workload. Several nodes can share a signal, and client saturation or a configured target rate can also constrain throughput. Confirm a suspected bottleneck by changing one condition at a time and repeating the trial. See [the diagnostic method](docs/measurements.md#bottleneck-analysis) for eligibility rules and limitations.

### Client or Cassandra limit

**Monitor → Data and disk space** shows how many GB YCSB has created, and for each node the free space at the start, the free space now and the size of the Cassandra data. It updates every 5 seconds, also during the benchmark. The free space needs SSH monitoring. **Monitor → YCSB settings** shows the settings of the running YCSB process, with every property under **All YCSB properties**. Both are saved with the run, shown in **Results** and exported to the **Storage** and **YCSB settings** sheets in Excel. See the [definitions](docs/measurements.md#data-and-disk-space).

During Load and Run, DBMetron also records the CPU and network of the machine that runs YCSB. SSH monitoring is not needed for this. **Monitor → YCSB machine** shows the live usage and states whether the client, the nodes, the target rate or none of them was near a limit in the last minute. **Results** keeps the same assessment for each phase, and the Excel export adds the **YCSB machine** sheets. If the YCSB machine was near its limit, do not attribute the throughput to Cassandra. See the [rules](docs/measurements.md#ycsb-machine).

### Adjust the heap on one node

1. Open **Infrastructure → Check monitoring → Verify all metrics**, then select **JVM heap** on the intended node. Check the last sampled heap usage and maximum against the configured flags.
2. Clear **Use the deployment defaults**. Enter Xms and Xmx in MiB, with Xms at least 256 and no greater than Xmx. Reserve headroom for off-heap allocations, file cache and the operating system. Check the container limit separately.
3. Choose **Save heap** and confirm the target. DBMetron backs up `jvm-server.options` on that node and writes only the two heap options. The dedicated editor never sends the YAML document to the browser. Use **Restore heap** in this dialog to recover a prior pair of flags.
4. Check cluster health, explicitly approve **Restart Cassandra**, then run **Verify all metrics** again. Environment variables, container recreation or service overrides may affect the effective heap. Compare the runtime readings before your next experiment.

The diagnostic view never saves settings or restarts services. The controller's YCSB heap is separate from the Cassandra heap.

### Live JMX charts

Open **Monitor → Cassandra JMX by node** after the first paired Load sample. **Follow experiment** shows the newest phase with readings. Choose **Load** while Run is active to review loading, or choose **Run · Baseline** for the measured workload. The node selector shows all nodes together or one node. Each line uses one node's color and its legend shows the latest value. The controller retains the last 120 readings per node and phase for the current trial, including across page reloads. New trials start with empty live charts.

| Chart | Value at each sample |
| --- | --- |
| Heap used and committed | Current JVM usage and committed memory in MiB |
| Initial and maximum heap | Effective JVM sizes in MiB where reported |
| Heap used (%) | Used heap divided by the JVM maximum |
| JVM collections | Number of collections during the interval |
| JVM collection time | Collection time in ms during the interval |
| Pending compactions | Tasks waiting at sample time |
| Completed compaction tasks | Tasks completed during the interval |
| Compacted | MiB compacted during the interval |
| Live SSTables | Live disk space for the benchmark table in MiB |
| Live SSTables / RAM | Live table size as a percentage of host RAM, which can exceed 100% |

Open a saved run in **Results**, choose a phase and find **Cassandra JMX** under each IP. Select two or more runs and choose **Compare** to overlay experiments for each IP. Charts use seconds since the start of the selected phase. Gaps indicate missing values. If a probe stops, the trace ends at the last available sample. Use **Verify all metrics** if a node has no JMX readings. Saved experiments with JMX samples work without rerunning them.

### Local JMX setup over SSH

1. Under **Infrastructure**, run **Check monitoring** and **Verify all metrics**. Check the SSH fingerprint before accepting a new host.
2. On each affected row choose **Fix all** to review missing packages, verify them and review supported JMX repairs. **Configure JMX** goes directly to the file review. Only the selected node is changed. Each write requires confirmation. If the SSH account cannot read the files, review again with sudo.
3. DBMetron recognizes the standard Cassandra 5.0 local branch in `/etc/cassandra/cassandra-env.sh` on native deployments or in a single recognized local Docker container. It can correct the port or re-enable a commented local option. It checks the reviewed revision, saves a private timestamped backup next to the file and verifies the replacement. **Restore configuration** selects a JMX backup from that node. Restore also saves a backup and refuses unrelated shell changes. Container-local backups require persistent configuration storage to survive container replacement.
4. Check cluster health, then approve **Restart Cassandra** separately on one node at a time. Wait for readiness and run **Verify all metrics** again. A successful file write alone cannot confirm that a service picked up the configuration.

Keep JMX on loopback. DBMetron checks the port 7199 listener inside the Cassandra network namespace and connects to `127.0.0.1:7199` over a local Java process. It never opens a firewall port or changes authentication, TLS or password files. A remote policy, service override, custom YAML JMX settings, restricted Docker socket or protected MBeans may need administrator intervention. Automatic editing refuses unrecognized layouts. If JMX requires credentials, leave its security policy in place. The collector does not submit JMX credentials. The SSH and sudo passwords are separate from JMX access.

### Strict Research Mode

**Thread counts are locked for measurement.** Automatic calibration may choose the initial counts before the first Load. Strict mode rejects automatic recovery at the API boundary, keeps the pair fixed across repetitions and sweep points, and stops on failure. An operation limit smaller than the chosen Benchmark count stops the experiment. No worker count is silently reduced in strict mode. The pair is recorded in `measurement.thread_counts` in `run.json`.

Select **Experiment → Start conditions → Strict Research Mode** for fixed-topology Cassandra trials with SSH to all nodes. This option starts off so existing CQL-only experiments remain available. It is independent of the **Research** thread-calibration preset.

- Every trial, including each repetition and sweep point, checks the active nodes before dataset reset, thread calibration and Load. The first storage check uses `system.local` because the test table may not exist yet. An unsuccessful strict preflight stops the series and preserves the previous dataset.
- After schema creation, strict trials verify the benchmark table before Load and again before Run, including after a cold restart. The controller checks all recorded Load and baseline Run samples. Missing counters or an interrupted probe invalidate the trial. A later failure cannot undo an already approved reset.
- **Results** includes `monitoring_validation.json` even when the initial check stops the experiment. Inspect the per-stage versions, host identities, counter samples and missing groups. Normal mode records preflight gaps and proceeds with available metrics. Separate calibration and host-only recording jobs do not use this experiment gate.

### Establish SSH access

DBMetron needs a running SSH server before it can check a host. If SSH is unavailable, use the Ubuntu host console to install and start it. Skip this step if you already have SSH access.

```bash
sudo apt-get update
sudo apt-get install -y openssh-server
sudo systemctl enable --now ssh
```

**On the controller**, the wizard checks for an SSH client. If it is missing on Ubuntu, run `sudo apt install openssh-client` and rescan. On macOS, check `/usr/bin/ssh`. Choose the login method supported by each node.

**Password access** uses a direct SSH connection to the entered IPv4 address and port (default 22). It requires SSH password authentication on the node. If the server requires a key or additional factors, use the existing OpenSSH setup instead. The password belongs to the Linux account. Cassandra credentials belong to a separate protocol.

The controller checks the SSH host key against its `~/.ssh/known_hosts`. A conflicting key blocks login. For an unknown key, compare the SHA256 fingerprint in the dialog with the value from the node console or administrator. Cancel if you cannot verify it. Approval applies to this login and leaves the file unchanged.

**Key access** uses the controller's OpenSSH configuration or agent. Leave the password field empty. If you need a new key, generate it as your controller account. Keep existing keys intact.

```bash
ssh-keygen -t ed25519
```

For each node, verify the host key fingerprint against a trusted source on first connection, install the controller's public key if needed, and test noninteractive access. OpenSSH key mode requires an already trusted host key. Replace the sample account and addresses before running these commands.

```bash
for ip in 192.168.1.101 192.168.1.102 192.168.1.103; do
  ssh-copy-id "lab@$ip"
  ssh -o BatchMode=yes -o StrictHostKeyChecking=yes "lab@$ip" 'uname -s'
done
```

If your key has a passphrase, load it into an SSH agent available to the process running DBMetron. Reopen DBMetron from the desktop launcher or run `bash install.sh --launch` in the source directory.

### Check and install monitoring dependencies

1. In **Infrastructure → Connect by IP**, fill in the IPv4 address, **SSH / sudo username** and optional **SSH password** on **Node 1**. Open **SSH port and authentication** to change the port or select a named key such as `id_lab` under `~/.ssh`. Choose **Check node** to inspect only this IP. You can do this before saving a connection and even if Cassandra is absent.
2. Use **Add node** for additional addresses. **Check monitoring** inspects all rows. **Disk space** shows the free and total size of the filesystem that holds the Cassandra data on each node, or of the system disk if no Cassandra installation is found. It also shows the host name and the time of the check. While **Infrastructure** is open, the reading updates every 5 seconds, or every 30 seconds while a job runs. It pauses during calibration, warmup and the benchmark so that it does not affect the results. Select **⋮** under **Actions** to open the actions for a node. In managed mode, add your hosts, fill in their Linux logins and optional passwords, select **Save**, then **Check monitoring**.
3. Review the **Apache Cassandra** and **Monitoring** columns separately. The read-only check looks for Cassandra packages, common executable paths, the service, a running JVM and recognizable Docker containers. **Not detected** means no visible evidence was found. Custom installations or limited Docker permissions can hide a database. Only **Check and connect** checks cluster membership over CQL.
4. **Review installation** lists eligible Ubuntu hosts and their missing packages. Select only the intended hosts. Enter a separate sudo password for each selected account if required, even if it matches the SSH password. Leave it empty for non-interactive sudo. Select **Install missing dependencies** and confirm the exact IPs and packages. Each plan expires after ten minutes, allows one attempt, and requires a fresh check if the host or package list changes.
5. The controller checks the installed tools again and verifies live readings after installation. **Verify all metrics** takes two samples about one second apart on each node. Inspect the check marks for SSH, Python, iproute2, Java, probe tools, CPU, RAM, network, disk, Cassandra identity, JMX, JVM garbage collection, compactions and SSTables. **Available** describes a package check. **Verified** requires live readings for all groups. **Host only** means Cassandra was not detected.
6. In IP mode, select **Check and connect** to verify Cassandra membership and save the connection. In managed mode, review the Docker checks separately.

The dashboard keeps a temporary SSH session handle in the current tab. The controller reuses the authenticated transport for checks, hardware inventory and live samples. Passwords are excluded from profiles, logs, command arguments and exports. The sudo password is used only for the confirmed request. Select **Disconnect SSH sessions** to close password connections. They expire after about 15 idle minutes when no job is running. After reloading the page or losing a session, enter the password again and run **Check monitoring**.

Automatic package installation requires Ubuntu, APT and sudo permissions. DBMetron can request missing `python3` and `iproute2` packages on the host. For a detected native deployment it can also request `openjdk-17-jre-headless` and `coreutils`. Review the APT plan carefully because installing a JRE can affect the system Java selection. For Docker, supply a compatible image and allow the monitoring account to run the probe inside the container. Host packages cannot repair missing tools inside an image. APT refreshes repository metadata and can install required dependencies. This operation never installs, starts or configures Cassandra or Docker. It leaves SSH settings and swap unchanged. The controller sends the measurement probe over SSH on demand, so there is no permanent agent to install. No sudo access is needed for routine host sampling on a standard Ubuntu installation.

If the node requires an interactive terminal or blocks the package commands, ask its administrator to install the missing tools locally, then check again. Keep existing access controls in place.

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends --no-remove --no-upgrade python3 iproute2
```

Other Linux distributions support checks and monitoring when the prerequisites are present. Use their native package manager to install missing tools. If a browser session disconnects during installation, wait for the remote operation to finish and run a new check.

## Record without a workload

Use this mode to establish an idle baseline or measure a workload generated by a separate client. It runs without YCSB traffic or a database load.

1. Connect the existing cluster with SSH monitoring enabled, or save the dedicated hosts under **Manage with Docker**. A standalone recording includes every saved host, including any spare managed hosts.
2. Open **Monitor**. Set **Duration (seconds)** from 10 to 86,400, then select **Start recording**. Leave the controller running. Use **Stop recording** to finish early and save the available samples.
3. Each card shows CPU, RAM, receive (RX) and transmit (TX) rates. The table includes MiB, interface names and sample times. The first rates appear after two counter reads, normally about five seconds apart. A failed host displays an error while the remaining hosts continue.
4. Open **Results** and expand the recording. Compare time-weighted averages and peaks for each host. Download `resources.csv` for the individual samples and `run.json` for configuration, warnings and summaries.

CPU and RAM describe the Linux host. The monitored network interface is the one associated with the configured IP. For managed Docker installations, cgroup v2 can provide additional container CPU and memory figures. SSH access is necessary for host metrics. A CQL-only connection still supports workload throughput, latency and error measurements.

During a YCSB experiment, DBMetron automatically collects metrics from the participating nodes when monitoring is enabled. Finish a standalone recording before starting another job.

## First experiment

Open [02 · Experiment](http://127.0.0.1:8080/#experiment). These settings provide a short functional check. Allow extra time for the initial data load and startup.

| Setting | Suggested value |
| --- | --- |
| Logical dataset | 1 GB · 1,000,000 records |
| Workload | B · 95% reads and 5% updates |
| Request distribution | Uniform |
| Calibration thread counts | 8, 16 for a short functional test |
| Calibration sample | Fast · 100,000 records · 15 seconds · 5 repetitions per count |
| Target throughput | Maximum (`0`, no limit) |
| Replication factor / consistency | 1 / ONE |
| Compression | Off |
| Warmup / measurement | 10 s / 30 s |
| Topology change | None |

1. Check the target nodes, storage estimate and start conditions. Leave **Cold start** off for a standard run.
2. Select **Run experiment**. Review the exact host and keyspace list before confirming. The controller resets previous benchmark data, calibrates the threads in Automatic mode and loads a fresh dataset.
3. In [03 · Monitor](http://127.0.0.1:8080/#monitor), follow the phase log, throughput, per-operation p99, errors, and available host samples.
4. In [04 · Results](http://127.0.0.1:8080/#results), expand the run. Check the error count and monitoring warnings before downloading the files.

### Execution modes and throughput sweeps

Open **Experiment → Benchmark execution mode**. Start with **Time-based** for a steady-state comparison. Choose a fixed number of operations to measure the cost of completing the same amount of work.

| Mode | Stop condition | Typical use |
| --- | --- | --- |
| **Time-based** (default) | First YCSB status interval covering the duration | Compare throughput and per-node resource use over equally long windows |
| **Operation-based** | Requested transaction count, up to 2 billion | Compare elapsed time and resource cost for the same work |
| **Hybrid** | Operation count or YCSB time limit, whichever comes first | Bound a long count-based test and report which limit ended it |
| **Throughput sweep** | Timed measurement at every requested rate | Plot achieved throughput, latency and resource consumption against the offered load |
| **Full Dataset Coverage** | One verified read of every initial key per pass | Measure completion time and consumption for a known volume |
| **Automatic Dataset Size Sweep** | Repeat the chosen protocol at each listed size | Study scaling under full coverage or fixed duration |

### Automatic Dataset Size Sweep

1. Connect the cluster and enable SSH for per-node measurements. Use a dedicated test cluster with sufficient free disk space on every host.
2. Select **Experiment → Automatic Dataset Size Sweep**. Start small with `1, 2, 5` GB. The editable default sequence is `1, 5, 10, 25, 50, 100, 250, 500, 1000`. It inserts 1,941 GB of logical field data per repetition across all sizes. Replication, compaction, metadata and retained snapshots can consume additional space.
3. Choose **Full Dataset Coverage** for a complete read of every initial key. For a fixed observation window with any standard or custom mix, choose **Time-based**. The timed protocol makes no key coverage guarantee, but Results shows the coverage it reached.
4. Set repetitions per setting. Automatic thread selection calibrates on the first size and then holds both counts constant. Manual selection is useful when comparing against a fixed client configuration. The requested throughput applies to Run. Load is uncapped.
5. Review the entire size list, cluster identity, reset scope and possible restarts. A failure or cancellation stops the series. Each completed run has its own files. Check the original approved keyspaces and the available disk space before confirming.
6. In **Results**, switch the series or an individual run between **Load** and **Run · Baseline**. Expand the latency, resource, cost and memory sections. Use **Select series → Compare** to match nodes by IP and choose the phase. **Export Excel** includes separate size charts and statistics for both phases.

The size sweep accepts 2–32 distinct, increasing integer sizes of 1–2,000 decimal GB. Each GB represents one million records with ten 100-byte fields. Every trial starts with a fresh benchmark load. The actual live SSTable footprint depends on replication, compression, keys and unflushed data. Use the measured footprint alongside the logical size.

### Full Dataset Coverage

Choose this mode on its own or within a size sweep. The controller sets Workload C, reads all fields and disables warmup. Random access without replacement uses a reproducible seed (default 42). Sequential access visits ascending numeric key IDs. Cassandra partitions those keys independently of their numeric order.

One pass requests every initial key exactly once. Each worker receives distinct tickets. The controller checks the requested count, the number of issued tickets, nonempty successful reads and YCSB status totals. An empty response or failed read invalidates the run. Field contents are outside the scope of the key presence check. Repeated passes start fresh YCSB clients against the same loaded table. Repetitions reload the data. A Cassandra cold start, when selected, occurs once after each load. Operating system caches remain intact.

### Throughput sweep

For a first automatic sweep, select **Throughput sweep**, replace the default `0` with `5000, 10000, 15000` and set **Duration per target** to 60 seconds. With two repetitions the controller runs six fresh loads and six measurements after a single confirmation. The default `0` applies no limit, so YCSB runs at the maximum rate its thread count reaches. Enter 1–64 distinct, increasing integer targets. You can include `0` in a list to add a run at the maximum rate, which always runs last. Latency in that run is measured from the actual start time, while limited runs use the scheduled start time, so do not compare the two directly. Thread saturation stops calibration only. The sweep visits every target unless the job fails or is cancelled.

**Repetitions per target** defaults to one and accepts 1–30. For research, start with five or more repetitions and check the variation. The controller repeats each target before advancing. Automatic mode calibrates once and reuses the chosen load and benchmark thread counts. Manual mode preserves both counts. Each trial resets the approved benchmark data, loads a new dataset and performs the selected start procedure. Cold start restarts Cassandra for **each** trial. Allow time and disk space for repeated loading and snapshots. An aborted series keeps the runs already saved.

Operation-based, Hybrid, sweeps and repeated runs require a fixed topology. For a managed topology change, use one Time-based run. In Operation-based and Hybrid, optional warmup runs in a separate YCSB process. Warmup traffic does not consume the operation budget. Startup, in-flight operations and shutdown can increase elapsed time beyond a requested limit. See [Measurement protocol](docs/measurements.md) before comparing different modes.

### Save profiles and run again

**Saved profiles** in **02 · Experiment** keeps every setting on that page under a name, separately for each database and connection mode. Select a profile and click **Load** to fill the form. Profiles are stored in `profiles.json` on the controller. Sudo passwords are never included.

**Run again** in an expanded run in **Results** restores its settings and starts the normal **Run experiment** review. Nothing is deleted before you confirm the listed nodes and keyspaces. A run that belongs to a series repeats the whole series. If the original run calibrated its threads, the measured counts are reused as manual counts, so that the runs stay comparable. The confirmation warns if the connected nodes differ from the original ones. A cold start stops at the form first, so that you can enter sudo passwords.

### Workloads and fresh datasets

Open **Experiment → YCSB workload** to choose a YCSB CoreWorkload preset or a custom mix.

| Preset | Operation mix | Default key distribution |
| --- | --- | --- |
| A | 50% reads, 50% updates | Zipfian |
| B | 95% reads, 5% updates | Zipfian |
| C | 100% reads | Zipfian |
| D | 95% reads, 5% inserts | Latest |
| E | 95% short scans, 5% inserts | Zipfian |
| F | 50% reads, 50% read-modify-write transactions | Zipfian |

Selecting a preset resets **Key distribution** to the value shown above. Choose **Uniform** explicitly to reproduce older uniform runs. The dashboard also supports Zipfian and Latest. For mixes with inserts, the Zipfian key space is sized from the dataset, so every execution mode uses the same distribution. Do not pool Zipfian insert runs with those recorded by v0.19.0 or earlier. Workload E draws scan lengths uniformly from 1 to 100 records.

**Custom** accepts read, update, insert, scan and read-modify-write percentages with up to two decimal places. They must total 100%. For example, enter 35, 20, 10, 10 and 25 respectively. With scans enabled, set the upper bound between 1 and 10,000 records. **Save custom mix** remembers one mix and distribution in the current browser. Each run stores its actual mix independently in `run.json`. Both calibration and measurement use that mix.

Allow extra disk space for inserts. The initial dataset size excludes records added during warmup or measurement. Repeated calibration trials on a shared table may overwrite keys from earlier trials. Use the same mix, distribution and timing for comparable results.

Cassandra settings include replication factor, consistency (`ONE`, `QUORUM`, or `ALL`), and optional LZ4 compression. Each record contains ten 100-byte fields. Keys, metadata, replication, compaction, and compression affect actual disk usage.

Every **Run experiment** first deletes all data in Cassandra to free disk space on every node. This includes keyspaces that DBMetron did not create. The confirmation lists every keyspace and marks those. Even workload C needs an initial insert phase. A cancelled job can leave a partial dataset, which the next run removes.

- **Removed:** every keyspace except Cassandra's own (`system` and names that start with `system_`), and all snapshots on every registered node. Roles and passwords in `system_auth` stay. The controller verifies the cluster identity first and never drops a keyspace that was not in the confirmed list.
- **Every node is checked** before calibration or Load, in every run of a series. DBMetron waits until the node no longer lists the removed keyspaces, clears its snapshots with nodetool over SSH, and reads the snapshot list again. The outcome per node is in `clean_start` in `run.json` and under **Clean start** in Results. A node that still lists a removed keyspace stops the run. Data that remains, for example snapshots without SSH or a keyspace created after the confirmation, is reported. Strict Research Mode stops instead.
- **Clean on request:** in **Infrastructure**, select **Clean data on all nodes** under **SSH monitoring setup**, or **Clean data** in a node's **Actions** after **Check monitoring**. Dropping a keyspace affects the whole cluster, so the action always covers all nodes. It lists the keyspaces and snapshots before you confirm. Saved results are not affected.
- **Free up space on one node:** after **Check monitoring**, select **Free up space** under **Actions**. It lists each kind of file with its size before you confirm.
  - Cassandra: snapshots and files of dropped tables, commit log segments (flushed to data files first), rotated logs, heap dumps and JVM crash reports, and temporary DBMetron files.
  - System: downloaded APT packages, system journals older than 7 days, rotated files in `/var/log`, crash reports and core dumps, and old versions of Snap packages. Clear a checkbox to keep an item.
  - Unused Docker images and build cache are listed but not selected. Stopped containers and volumes are never removed.
  - Current keyspaces, settings, configuration backups and active logs stay. If CQL is unavailable, data files and the commit log are skipped because the live tables cannot be confirmed.
- **What takes up space:** the same window lists the largest files and folders on the system disk and on native Cassandra data disks, largest first. This needs sudo. DBMetron labels the locations it knows and shows the rest as **Not recognized**. It never deletes anything from this list. For Docker, sudo is needed to see the host as well as the container.
- **Load retries** only remove the dataset of the failed attempt, after checking its table identity.
- **Run calibration only** leaves the experiment dataset in place. Host recordings and node joins do not run calibration or reset the dataset.

> [!WARNING]
> Use a dedicated test cluster. Every run deletes all data in it, permanently, even if the run fails later. Back up data you need before confirming. Empty table directories, commit logs and operating system caches can remain. A fresh dataset does not guarantee cold caches.

## Automatic thread calibration

Open **Experiment → Experiment threads**. Both **Load threads** and **Benchmark threads** accept integers from 1 to 4,096. Check the two counts before starting.

- **Automatic** (default) measures the two phases independently on the starting topology. The visible counts are fallbacks if the time limit expires before a phase produces a usable measurement.
- **Manual** runs YCSB with the two counts you enter and skips calibration. The confirmed data reset, fresh load and optional Cold start still apply.
- To reuse a result, click **Apply recommended threads** in **Monitor** after calibration or **Use saved threads** in **Experiment** for the same nodes. Both switch to Manual. Review the counts and select **Run experiment**.

DBMetron records the actual counts in `run.json`. Automatic and standalone calibration save the latest pair in `thread-settings.json` for the connection mode when at least one phase has a measurement. A run with two fallbacks leaves previous recommendations intact.

For automatic selection, open **Experiment → Automatic thread calibration**. Choose the workload, distribution, replication, consistency and compression. Leave the final target at **0** for an uncapped measurement, or choose a positive rate for the experiment. Calibration always runs uncapped.

| Mode | Calibration dataset | Seconds per benchmark | Example with 50 GB |
| --- | --- | --- | --- |
| **Fast** | Fixed 100,000 records per load | 15 by default | 100 MB |
| **Standard** (default) | 10% of the experiment dataset per load | 30 by default | 5 GB |
| **Research** | One full dataset shared by all benchmark trials | 60 by default, configurable to 120 | 50 GB |

Switching mode sets its default duration. Fast and Standard accept 5–600 seconds. All sizes are logical, using 1,000 bytes per record. The panel updates the size and maximum calibration insert volume as you edit the form.

- **Fast and Standard** create a fresh table for every load sample. Benchmark trials share the last table loaded by the winning count. Allow space for all trial tables. With 13 counts and five repetitions, Standard on a 50 GB dataset can write 325 GB before replication and overhead.
- **Research** builds one full calibration table. Each load sample inserts a distinct range of keys. If the load sweep stops early, the winning count completes the remaining range. This final fill is excluded from ranking. All benchmark samples use the same table. Prior updates, caches and background compaction can affect later samples. The main experiment still starts with its own fresh dataset.
- **Thread counts** accepts 2–13 distinct values between 1 and 4,096. Defaults double from 1 through 4,096. High counts can exhaust the controller's memory or OS thread limit. Narrow the range to fit the lab.
- **Saturation threshold (%)** defaults to 3 and accepts 0.1–100 in steps of 0.1. Each phase stops independently after three successive counts without the requested improvement over the last qualifying median. For example, if throughput levels off at 16, DBMetron tests 32, 64 and 128 before skipping 256 through 4,096.
- **Total timeout (minutes)** defaults to 60 and accepts 1–10,080 whole minutes. A single time budget covers calibration setup, both sweeps and any Research fill. At expiry, DBMetron stops the active calibration process, cleans up and continues the experiment with the best available counts. Process shutdown and temporary keyspace cleanup can take additional time. The existing per-trial limits of 30 minutes per load and benchmark duration plus 120 seconds still apply.

The dashboard requests **five samples** per count. At timeout, even one completed successful sample can qualify a count. DBMetron excludes the interrupted sample. If a phase has no eligible count at timeout, it uses that phase's visible fallback. Cancellation, unconfirmed cleanup and ordinary errors still stop the run.

A failed trial stops escalation in its phase and disqualifies its count. Eligible counts are ranked by median operations per second, with ties favoring fewer threads. The table reports p99 without a threshold.

### Sustainable Thread Calibration

Enabled by default in the dashboard. The regular five samples rank the candidates. For **Load** and **Benchmark** independently, DBMetron then checks up to three candidates in rank order, stopping at the first successful check. View **Sustained throughput checks** in Monitor or Results. The target defaults to 60 seconds and accepts 15–300 seconds.

- Load uses a separate trial table and a continuous insert batch sized from the measured rate, with 35% headroom and an upper bound of one experiment dataset per candidate. A full dataset may finish before the time target. This checks completion at that volume, which can be too short to assess drift.
- Benchmark uses the original calibration workload for the longer of the sample duration and the stability target. The rate stays uncapped.
- Errors, stalls, insufficient duration on a partial Load and a late rate below 80% of the early rate disqualify the candidate. A failed check is excluded even if the calibration deadline later expires. A timeout can leave the best available count **unverified**. If all attempted finalists fail and no eligible fallback remains, calibration stops.
- The total calibration timeout includes the extra checks. They can add up to three full dataset writes, plus extra workload traffic. Review disk space, the replication factor and the estimated insert volume before confirming. API clients enable the checks with `calibration.sustainable=true` and set `calibration.stability_seconds`.

### Disk space and Load recovery

1. **Run experiment** checks the free space on every node over SSH before you confirm. It adds the space that cleaning will return and compares the result with the estimated need, including replicas and compaction. If the largest dataset does not fit, the confirmation starts with a warning and shows the largest size that does. Nothing is deleted before you confirm.
2. Use **Infrastructure → Verify all metrics** to inspect free space on the Cassandra data filesystem. The local JMX helper discovers the configured data directories on each node. After cleaning, a preflight compares the least available data filesystem per node with twice the logical volume multiplied by the replication factor and divided by node count. The estimate assumes even placement and reserves room for compaction. Snapshots, commit logs, index growth and placement skew may require more space.
3. **Low** stops the attempt before the next write stage. **Watch** signals a larger possible calibration footprint. DBMetron accounts for accumulated trial writes, rechecks if the budget would be exceeded and checks again after calibration. **Unknown** appears when SSH, local JMX or filesystem access is unavailable. Strict mode stops on unknown capacity. Standard mode warns and permits CQL-only use.
4. **Load retries per insert** defaults to 20 and accepts 0–100. A node that stops answering for a few seconds makes inserts time out. YCSB alone ends each Load thread at its first failed insert, so one short pause stops the whole Load. DBMetron waits about 3 seconds and sends the same record again. The default outlasts a pause of about one minute. The Load still fails when an insert runs out of retries. Set 0 to stop at the first failure.
   - Results report every failed attempt under **Errors** and in `errors.log`, with the same node evidence as a failed Load.
   - Load throughput includes the waits. Load latency covers successful attempts only, so it hides the pause. Do not compare it with a Load without retries. A Load without failed attempts is measured as before.
   - **Disk stall** in the diagnostics means that a disk was at least 90% busy but completed fewer than 10 operations per second. The device stopped answering. Look for disk timeouts in the kernel log of the node with `sudo dmesg -T | grep -i timeout`. Do not use such a run for a comparison.
   - Many retries without a disk stall mean that the nodes cannot sustain the Load rate. Lower the Load threads and keep the same count for every size you compare.
   - Calibration trials never retry, so a thread count that overloads the nodes is still rejected.
5. **Experiment → Start conditions → Automatic Load Recovery** is off by default. Enabling it authorizes up to two new attempts after a Load that failed despite its insert retries. For example, a failed Load with 128 threads can retry at 64 and then 32. Each retry confirms dataset ownership and table identity, removes only the incomplete benchmark dataset, and loads from the beginning. No in-place resume or change to Benchmark threads is performed. A reduced count applies to that run only. The next run in the series starts again with the planned count, and may need its own retry. Series statistics exclude Load measurements taken with a reduced count. API clients must set both `load_recovery` and `confirm_recovery` to true.
6. Each attempt keeps its own ID, logs, metrics and outcome. The next attempt records `test.retry_of`. Cancellation, Run failures, no confirmed inserts, changed ownership, known storage failures, out-of-memory events and non-timeout driver errors other than overload stop recovery. Strict mode disables it. Failed attempts are excluded from completed-run summaries.

### Failure diagnostics

Failed operations in the Run phase do not discard the measurement. The run completes, reports its error count and percentage, and the series continues. A run fails when every measured operation failed, or in Full Dataset Coverage when any read failed. An insert that still fails after its retries stops the Load phase, because the dataset would be incomplete.

Each run has its own `errors.log`. It collects failed operations per YCSB interval, driver exceptions, interrupted host monitoring, Cassandra log events and the error that stopped the run. Identical consecutive entries are counted once.

Expand the attempt in **Results** and open **Failure diagnostics**. Review the driver exception types, observed insert totals, nearby node metrics, Cassandra event counts and suggested checks. Download `failure.json` for the evidence and the phase log for the driver details. The Java helper captures up to 32 exceptions per YCSB process with available acknowledgement counts, consistency and write type. It omits record keys, values and raw exception messages. Older logs cannot recover missing driver exceptions.

SSH monitoring uses read-only log access under the existing account. Native nodes use new bytes from `/var/log/cassandra/system.log` with a service journal fallback. Docker nodes use container logs. The remote helper classifies a bounded tail, up to 256 KiB and at most 800 journal or Docker entries. Only categories, counts and available node timestamps are returned. Rotation, access restrictions and missing observations are reported. Calibration reports can show events covering the whole sweep. A log event can involve unrelated work. Check timestamps and repeat under controlled conditions before assigning a cause.

**Planning time.** A full Research benchmark sweep at 60 seconds takes 13 × 5 × 60 seconds, or 65 minutes, before loading and startup. Increase the timeout or narrow the search if the dashboard warns about the expected duration. **Run calibration only** preserves the current experiment dataset. **Run experiment** removes the confirmed previous data before calibration, even if calibration later times out.

Watch **Throughput by thread count** in **Monitor**. Each line shows median operations per second for one phase. Hollow markers indicate incomplete sample sets. The live rate comes from YCSB status updates and does not determine the winner. Open **Results** to review the chart, selected counts, sample sizes and any configured fallback. DBMetron attempts to drop its temporary `dbmetron_tune_*` keyspace on completion, failure, timeout or cancellation. Check `calibration.cleanup` in the experiment's `run.json` after interruptions. On versions with the `allow_auto_snapshot` table option, 4.1 and later, DBMetron disables the automatic snapshot of its own tables before dropping them. Older versions may retain data after a drop until you clear the snapshots with nodetool.

### Cold start

Enable **Experiment → Start conditions → Cold start** for a Cassandra process restart after the fresh load. In IP mode, connect with SSH monitoring enabled and register every cluster member. Supply per-node sudo passwords if required. Only confirm when a service interruption is acceptable.

DBMetron checks restart access and node identities before removing data, restarts one Cassandra service or container at a time, verifies readiness and CQL identity, and records the elapsed time per node in `cold_restarts`. A failed readiness check stops the sequence. A cancellation cannot undo an issued restart.

The first YCSB status interval counts toward the baseline. Warmup is zero. This procedure restarts the Cassandra JVM and leaves OS page caches and saved Cassandra cache files intact. Use the same start conditions when comparing runs.

### Live YCSB progress

**Settings lock while a job runs.** Every page shows a status bar with the current phase, progress and time left. The Infrastructure and Experiment controls stay locked in every open browser until the job finishes. The Experiment page lists the settings of the running test. You can close the page without stopping the job. **Cancel job** asks for confirmation.

**Monitor** shows **Run elapsed time**, **Estimated run time left** (hours, minutes and seconds) and **Estimated run finish** in the browser's local time. Reopening the dashboard during a run resumes the same clock. Completed experiments show their total elapsed time in **Results** and store it as `elapsed_s` in `run.json`.

During a series the monitor also shows the current run, target, repetition, overall progress and series elapsed time. The estimated finish applies to the current run. Count-based estimates follow the measured operation rate. Hybrid uses the shorter estimate. **Show raw YCSB estimates** reveals the client's projection for its full operation budget. That projection can be many hours even when the timed phase will finish in minutes. The original logs are always preserved.

DBMetron estimates the remaining calibration trials, records to load, warmup and timed measurements. It revises the estimate as YCSB reports progress and drops skipped trials after saturation. The calibration timeout caps only the sweep estimate. Setup, restarts, topology changes and final checks count toward elapsed time but have no predicted duration. **Estimating…** means a usable rate is unavailable or the controller is waiting for Cassandra.

**Monitor** shows the last 70 output lines during calibration, loading and measurement. Clear **Follow output** to pause the view. The stage bar uses reported record counts during inserts and elapsed YCSB seconds during timed phases. The overall estimate assigns 25% to each calibration phase, 25% to loading and the remaining 25% to measurement and final checks. In Manual mode, loading occupies the first 75%. The estimate can advance in jumps after early stopping. Unknown-duration steps such as restarts may hold the estimate steady. Only a successful run reaches 100%.

## Hardware inventory

Open **Results**, expand a run and select **View hardware by node**. Download `environment.json` alongside the CSV files. Experiments that pass the initial gate, standalone recordings and managed joins get a snapshot before timed sampling starts. For a topology change the snapshot includes the participating hosts and the joining node.

The inventory includes CPU topology and frequency, RAM capacity, visible storage devices, network interface, link speed and MTU, operating system, kernel, virtualization, database version and NTP synchronization when available. Hardware reflects what the remote Linux host can see. A virtual disk, a VM's vCPU count or a virtual interface may differ from the physical host. Unavailable readings are null.

A CQL-only run records the database identities with `ssh_disabled` and makes no SSH inventory requests. If one host cannot be inventoried, its entry is marked `unavailable`. Check the per-node statuses before comparing runs. See the [inventory schema](docs/measurements.md#environment-snapshot).

## Results

Open a run and select **Load** or **Run · Baseline** to see CPU utilization, RAM utilization and RAM used in MiB over time for each IP. Enable SSH monitoring before collection. Existing archives with timestamped `resources.csv` samples work too. Each phase summary can include operation counts, successful ops/s, error rate and cost per successful operation.

A series report groups completed measurements by phase and the selected target or size. **Throughput sweep** plots requested and achieved throughput, per-operation median interval p99, CPU, RAM and network RX/TX by target. Expand **Repetition statistics** to inspect sample counts, means, sample standard deviations and two-sided 95% confidence intervals. Use **Select series** to prepare a comparison or workbook.

### Grouped repetitions

Completed runs with the same conditions form one row in **Results** with the mean and 95% confidence interval of throughput and p99. It does not matter whether they ran as one series or were started separately. Expand the row for every latency level, node resources, sample SD, coefficient of variation and the individual runs. Clear **Group repetitions** for a flat list by date.

Runs share a group only if the database, connection mode, nodes and their configured limits, Cassandra version, workload mix, distribution, dataset, replication, consistency, thread counts, target, warmup, measurement limits, start procedure, SSH monitoring and note all match. **Use the note to keep apart conditions that DBMetron cannot see**, such as a change in `cassandra.yaml`. Zipfian runs with inserts from v0.19 or earlier stay apart from newer ones because their key space had a different size. Incomplete runs never count. Failed operations and mixed DBMetron versions are flagged.

### Research indicators

Each run shows these values under **Load** and **Run · Baseline**, and grouped repetitions add the mean and 95% confidence interval. Values that need node data stay blank without SSH monitoring.

| Indicator | Needs |
| --- | --- |
| Dataset coverage and unique records accessed | A new run. Mixes with scans have no value in Run |
| Dataset-to-RAM ratio, CPU cost per million operations, network and disk bytes per operation | SSH monitoring on every node |
| Time to steady state | At least 12 reporting intervals, about one minute |
| Client saturation | YCSB on its own machine |
| Node imbalance for CPU, network, disk I/O and stored data | Two or more nodes with SSH monitoring |

**Protocol deviation and scaling** at the top of Results fills itself from completed runs with matching settings.

- **Throughput and p99 deviation** compare execution modes such as Time-based and Full Dataset Coverage. For Full Dataset Coverage, run Time-based with Workload C and **uniform** distribution.
- **Speedup and scaling efficiency** compare clusters with a different number of nodes. Connect to the smaller cluster, run the experiment without a target rate, then connect to the larger cluster and run the same experiment again.

See [Research indicators](docs/measurements.md#research-indicators) for the formulas and their limits.

### Compare experiments

1. Tick two or more runs with phase data in **Results** and click **Compare**. The labels R1, R2 and so on follow the visible history order.
2. Select a measurement phase. The default is **Baseline** when available. Choose **All nodes** or a specific IP. DBMetron matches hosts by IP, including when a node has been renamed.
3. Compare mean throughput and each operation's median or worst interval p99. YCSB measures the entire workload at the controller. Filtering by host applies to the per-node charts, including JMX.
4. Switch between time-weighted means and peaks. RAM is shown in percent and MiB. Network RX and TX are in Mbit/s. A dash indicates missing data, including nodes absent from that phase. Host measurements require SSH monitoring during the run.

The resource and JMX timelines align runs at the beginning of the selected phase. Select an IP to focus on one host. Review the latency mode, workload mix, target, topology and monitoring warnings before interpreting the differences. No new experiment is required to compare existing results.

### Export to Excel

Select one or more finished runs and click **Export Excel**. The controller builds `DBMetron-results.xlsx` locally. The installer adds XlsxWriter on the controller. No additional software is required on the database nodes.

**JMX Load** and **JMX Run** contain editable scatter charts with numeric time axes. Curves labeled R1, R2 and so on correspond to the **Runs** sheet. Each IP has its own charts. The adjacent **JMX Load data** and **JMX Run data** sheets contain their source values. Export includes both measured phases when available, even if the comparison displays only one. The selected node filter applies to these charts. Topology changes can also produce **JMX Transition** and **JMX After**. A chart requires at least one numeric value. Historical charts use up to 1,200 points per series. **Host samples** retains all original rows for all nodes.

When phase data is available, **Comparison** contains editable Excel charts and their numeric source cells for the selected phase, node and summary mode. Without an active comparison, the export defaults to baseline for experiments and observation for host recordings. **Runs**, **Performance**, **Nodes**, **YCSB intervals**, **Host samples** and **Calibration** retain all available data for the selected runs, regardless of chart filters. For size sweeps, **Size N Load** and **Size N Run** contain editable scatter charts against numeric GB values and memory ratios. For series, **Repetitions** summarizes the selected completed runs only. **Protocol deviation** and **Scaling** appear when the selected runs can be compared. **Performance** includes measured duration, stop reason and normalized costs. Missing measurements stay blank. Standalone calibrations can be exported even without phase charts. Review node IPs and notes before sharing a workbook.

### Delete results

Click the bin next to a run in **Results**, or select several runs and click **Delete selected**, then confirm. This permanently removes the run directories with their logs and CSV files from the controller. It does not remove data from the database nodes. Deletion is unavailable while a job runs. Export anything you need first.

### Saved files

The controller saves each run under `labdata/runs/<run_id>/` by default. The dashboard also provides individual downloads.

| File | Contents |
| --- | --- |
| `run.json` | Configuration, node identities, software version, timestamps, phase events, summaries, warnings, and completion status |
| `environment.json` | Pre-measurement hardware, software and network inventory per node after preflight |
| `monitoring_validation.json` | Cassandra trial checks, node identities, runtime versions, samples, failures and strict validation outcome |
| `series.csv` | One row per YCSB reporting interval for the entire workload |
| `resources.csv` | One row per monitored host and sample interval, present when host monitoring runs |
| `client.csv` | CPU and network of the machine that runs YCSB, one row per sample interval |
| `ycsb.log` | Raw YCSB output from the measurement process |
| `load.log` | Raw output from a fresh dataset load |
| `calibration.csv` | Per-trial throughput, latency, thread count, early and late rates for stability checks, and outcome |
| `failure.json` | Load or Run failure evidence, driver exception types, per-node peak signals and log summaries when available |
| `errors.log` | Reported errors of the run in time order, with phase and source. States when no errors were reported |
| `warmup.log` | Separate warmup output for Operation-based and Hybrid runs when enabled |
| `calibration.log` | YCSB output from automatic calibration. Standalone calibration uses `ycsb.log`. |

A cancelled or failed run may contain partial files. Before sharing results, review the exports for IP addresses, usernames, and local paths.

<details>
<summary>Print the latest run summary from a terminal</summary>

Set `DBMETRON_DATA` to the **Data** path shown during setup. For an in-place installation, you can also run this from the repository root.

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
- **Phases.** In standard runs, startup and optional warmup precede `before`, the main measurement for a fixed cluster. Managed changes add `transition` and optionally `after`. Load has a separate summary. The workload summary excludes startup and warmup. Cold starts go directly to the baseline. A reporting window belongs to the phase active when it arrives. Inspect `boundary=1` for windows that may span a topology change.
- **Latency.** A positive target uses the scheduled start of each operation (`intended`). A target of zero runs without a rate cap and uses the actual start (`observed`). Compare runs with the same latency definition.
- **Percentiles.** `series.csv` records available latency statistics for each operation in milliseconds, including p90, p99, p99.9, and p99.99. The phase summary reports the median and maximum of interval p99 values. **Neither value is a whole-run p99.** A missing percentile means no value was available for that operation and interval.
- **Host scope.** CPU and RAM cover the entire host. RX and TX include all traffic on the interface associated with the configured IP. Network rates are in Mbit/s and RAM is in MiB. Resource means are weighted by sample duration.
- **Run quality.** Check `complete`, `result.phases.before.errors`, and `result.monitor_warnings` together. An experiment can finish with operation errors or gaps in resource sampling.

See the [measurement protocol](docs/measurements.md) for formulas, phase boundaries, and sampling details.

For research comparisons, hold the controller location, dataset policy, workload, distribution, concurrency, target rate, topology, replication, consistency, and warmup constant unless one is the variable under study. Repeat each condition and retain the raw files.

## Docker lab

Use this mode when DBMetron should create and manage Cassandra containers on dedicated hosts. **Skip the node setup script for an existing Cassandra deployment.**

> [!WARNING]
> The node installer grants Docker group membership, enables services, disables swap until reboot, and sets `vm.max_map_count=1048575`. Managed startup can replace a container named `cassbench`. A benchmark run deletes all non-system keyspaces and all snapshots. Wiping a node permanently deletes the contents of its `<data_dir>/cassbench` directory.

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
4. Click **Save**, then **Check monitoring**. Review disk, clock, and memory warnings. Set **Initial node count** and click **Start**. Verify that every expected node reports `UN` (Up/Normal) in the status view.
5. Run a fixed-topology baseline using the [first experiment](#first-experiment) settings before testing a change.

### Join a node without YCSB

1. Prepare a dedicated Docker host with a fresh `cassbench` data directory. Verify SSH access. Keep the existing cluster running.
2. Open **Infrastructure → Manage with Docker → Add node**, enter the host settings, and select **Save** and **Check monitoring**.
3. Under **Expand the running cluster**, select the new member and click **Join cluster**. Check the name and IP before confirming. This starts Cassandra and can redistribute data.
4. DBMetron verifies the existing membership and cluster name on the seed, checks the target container and storage, and stages the image. Monitoring covers the active hosts and the new host during the join. The controller adds the new member to local state after verifying all expected addresses report `UN` on the seed.
5. Check **Status** and the saved **Managed join** record in **Results**. This standalone operation does not run cleanup. Review storage and compaction activity before starting another measurement.

If a join times out or is cancelled, the remote bootstrap may continue. Inspect the seed's status and the target container before taking any further action. A standalone join refuses to replace an existing `cassbench` container.

### Topology changes under load

- **Add one node.** Register an extra host with an empty `cassbench` data directory. Leave it out of the initial node count. In **Experiment**, set **Topology change** to **Add a node** and choose the **Target node**. DBMetron pulls the image before measurement and starts the node during the transition.
- **Remove one node.** Choose **Remove a node** and select an active non-seed node. Ensure the remaining nodes can satisfy the replication requirements of all keyspaces. DBMetron requests a normal Cassandra decommission.
- **Compare phases.** Set a positive post-change duration to collect `after` samples. Compare them with `before` and inspect `transition_seconds` in `run.json`. Transition traffic uses the joining host's RX or the leaving host's TX and includes other traffic on that interface.

Stopping a managed cluster preserves its data. Cancelling an experiment can leave a remote bootstrap or decommission in progress. Check the actual cluster state before retrying.

## Configuration

Set environment variables in the shell that starts `bash install.sh --launch` or `./run.sh`. The table shows in-place defaults. The wizard uses the saved installation paths for data, SSH and YCSB unless overridden.

| Variable | Default | Purpose |
| --- | --- | --- |
| `DBMETRON_DATA` | `labdata` | Configuration, state, and run history |
| `DBMETRON_PORT` | `8080` | Loopback dashboard port |
| `DBMETRON_SSH` | `ssh` | SSH executable |
| `YCSB_HOME` | `ycsb` | YCSB installation directory |
| `DBMETRON_YCSB_DB` | `site.ycsb.db.CassandraCQLClient` | Cassandra binding class |

For example, to store results on a dedicated volume and use a different local port, start the controller with the following command.

```bash
DBMETRON_DATA=/mnt/benchmarks/dbmetron DBMETRON_PORT=8081 bash install.sh --launch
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
| Wizard does not open | Run `bash install.sh --no-browser` from source and open the complete printed link. If port 9090 is in use, add `--port 9091`. |
| Installation stops | Check available disk space and downloads from GitHub and PyPI. Correct any invalid `YCSB_HOME` override and reopen the wizard. |
| Dashboard unreachable | Verify that the controller process is still running. On the controller, run `curl -fsS http://127.0.0.1:8080/api/engines`. For remote use, check the tunnel and local port. |
| Connection check fails | Check the shared CQL port, advertised IPv4 addresses, cluster membership, and authentication and TLS requirements. Two addresses for the same host ID are rejected. |
| Profile changed in another browser | Reload the dashboard, recheck the selected IPs, and review the plan before starting the run. |
| SSH check fails | Verify the host fingerprint, user, port and credentials. Re-enter the login password if the session expired. Load a passphrase-protected identity into its agent. |
| APT installation fails | Check the selected host's sudo policy, package repositories and APT locks. Enter the sudo password for the selected account if required. |
| Missing CPU or network samples | Check `measurement.host_monitoring`, SSH access, Python 3, `iproute2`, and whether the supplied IP belongs to a local interface on the node. |
| Load fails or the table is missing | Review **Failure diagnostics** in Results. Inspect `load.log` or `ycsb.log`, check free space, and verify the recorded keyspace. Review the reset list before retrying. |
| Throughput stays below target | Inspect operation errors and **YCSB machine** in Results before attributing the limit to Cassandra. |

## Development

The controller bundles the [YCSB extension](dbmetron/workloads/java) and a compiled Java 17 JAR. Users need only a Java runtime. To rebuild with JDK 17 from the repository root, set `YCSB_HOME` to the YCSB 0.17.0 directory containing `lib/` and run the following commands.

```bash
build_dir=$(mktemp -d)
javac --release 17 -cp "$YCSB_HOME/lib/*" -d "$build_dir" dbmetron/workloads/java/*.java
jar --create --file dbmetron/workloads/dbmetron.jar -C "$build_dir" .
javac --release 17 -cp "$build_dir:$YCSB_HOME/lib/*" -d "$build_dir" tests/CoverageTest.java
java -cp "$build_dir:$YCSB_HOME/lib/*" CoverageTest
```


To build a desktop package from a clean checkout, run `python3 package_installers.py dmg` on macOS with hdiutil, or `python3 package_installers.py deb` on Ubuntu with dpkg-deb. For cross-building both packages on Linux, `python3 package_installers.py both` also needs mkfs.hfsplus from hfsprogs and the hfsplus and dmg commands from libdmg-hfsplus. Output files and SHA-256 checksums go in `downloads/`. The builder excludes credentials, results, virtual environments and downloaded runtimes.

The offline test suite uses Python and the project dependencies. It runs without a live cluster, Docker, SSH connections, or YCSB.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

The [experiment runner](dbmetron/experiment.py) coordinates phases and exports. The [YCSB module](dbmetron/workloads/ycsb.py) defines the shared workload and parses latency reports. The [collector](dbmetron/metrics.py) computes host measurements independently of the database.

Follow the [adapter development guide](docs/adapters.md) to add a database. Implement the [adapter contract](dbmetron/adapters/base.py), provide its YCSB binding, and register it in the [adapter registry](dbmetron/adapters/__init__.py). Use [Cassandra IP mode](dbmetron/adapters/cassandra_ip.py) as the example for connecting to an existing deployment. Keep database-specific schema and lifecycle operations in the adapter so new engines share the same measurement logic.
