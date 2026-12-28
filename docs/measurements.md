# Measurement protocol

DBMetron records two perspectives on each experiment. YCSB reports the throughput and latency experienced by the controller. An optional Linux probe measures resource usage on each monitored host. These streams share a time origin but have independent sample schedules.

## Files and identifiers

Each experiment has a directory under `labdata/runs/<run_id>/`, or under the configured `DBMETRON_DATA` root. CSV files use UTF-8, comma separators, and a decimal point. The `run_id` and `engine` fields identify the run and database in each row.

| File | Contents |
| --- | --- |
| `run.json` | Configuration, controller version, connection mode, database, node identities, Docker image IDs when available, cluster status, timestamps, events, warnings, and summaries |
| `environment.json` | Pre-measurement hardware and software inventory by host, available since v0.5.0 |
| `series.csv` | One row per YCSB reporting interval across the entire workload |
| `resources.csv` | One row per host and sample interval when resource collection is enabled |
| `client.csv` | One row per sample interval for the machine that runs YCSB |
| `ycsb.log` | Raw output from the YCSB measurement process |
| `load.log` | Raw insert output for a fresh load |
| `errors.log` | Reported errors of the run in time order, with phase and source. States when no errors were reported |

Early termination can leave partial files. Verify `complete`, operation errors, sample coverage, and `result.monitor_warnings` separately. Review usernames, IP addresses, paths, and connection parameters before sharing exports.

## Connection modes

Check `connection_mode`, `measurement.host_monitoring`, `nodes`, and `test` in the run metadata. A missing measurement is an unknown value. Treating it as zero would bias the results.

- **Connect by IP** (`ip`). The controller verifies node identities over CQL. A run deletes all non-system keyspaces and creates a new one whose name appears in `test.keyspace`. The adapter leaves flushing, compaction, cleanup, and membership changes to the cluster operator. Allow enough warmup time for the test conditions. If SSH monitoring is off, the run contains YCSB metrics only. If enabled, SSH collects Linux host counters for each declared address.
- **Manage with Docker** (`managed`). The controller manages Cassandra through SSH and Docker. A run deletes all non-system keyspaces and creates `ycsb`. Host monitoring runs throughout the measurement period. Container statistics require readable cgroup v2 counters and an active container.

The browser is outside the measurement path. Keep the controller's capacity and network location consistent across runs. For independent host measurements, use one database node per physical or virtual host.

## Timing and phases

1. **Preparation.** Check the YCSB installation and cluster. For managed topology changes, stage the joining node's image or verify replication requirements for removal.
2. **Reset, calibrate and load.** Remove confirmed prior benchmark data, use manual counts or select thread counts using a disposable dataset and load a new table. Each logical GB represents 1,000,000 records, each with ten 100-byte fields. Keys, metadata, replication, compression, and temporary files affect disk usage. The runner checks successful inserts before starting measurement. Managed Cassandra also flushes the table data and waits for pending compactions.
3. **YCSB startup** (`startup`). Standard runs record the first interval separately. With cold start, the controller restarts Cassandra after loading, records restart times and includes the first interval in the baseline. Host OS caches are retained. Host monitoring starts here when enabled. The initial data load and final cleanup fall outside resource sampling.
4. **Warmup** (`warmup`). Optional. The CSV files retain startup and warmup samples. The main workload summary in `result.phases` excludes them.
5. **Baseline** (`before`). Measure the initial topology. This is the main Run phase for a fixed cluster. Load is reported separately.
6. **Transition** (`transition`). Keep generating load during a managed addition or removal. Addition covers launch and bootstrap until Cassandra reports CQL readiness. Removal waits for decommission to complete. The timer for `transition_seconds` starts after the initial network counter read and stops before the final read. Both reads occur within the wider transition phase.
7. **After change** (`after`). Optional. The first reporting window can overlap the transition. The runner waits for that report before measuring the requested duration in full windows. When selected, cleanup on the original nodes follows YCSB shutdown.

The controller uses a monotonic clock for `elapsed_s` in both CSVs. The YCSB field `sec` follows its own reporting clock. Match records using the run ID, phase, and nearest time interval. The same row number can represent different times in each file.

## Workload measurements

| Field | Definition |
| --- | --- |
| `ops` | Current operations per second reported by YCSB |
| `errors` | Sum of counts in categories ending in `-FAILED`, excluding duplicate `Intended-` categories |
| `read_*_ms`, `update_*_ms`, `insert_*_ms`, `scan_*_ms`, `readmodifywrite_*_ms` | Per-operation average and available p90, p99, p99.9, and p99.99 values in milliseconds. The last two use `p999` and `p9999` in column names. |
| `boundary` | Set to 1 for the first report during a transition and the first report after a transition |
| `phase` | Phase active when the controller received the report |

A positive throughput target uses intended latency, measured from the scheduled start of an operation. With target zero, YCSB runs without a rate cap and DBMetron uses observed latency from the actual start. Keep the same definition across experiments. Workload C has no updates, so the update columns remain empty.

Each reporting window nominally covers five seconds. The summary includes boundary windows. For a sensitivity check, recompute summaries excluding rows with `boundary=1`. Intervals without a completed operation are kept with zero throughput. Version 0.19.0 and earlier omitted them in Load and in count-based runs. A short transition can finish between two reports, leaving no YCSB sample assigned to that phase.

During Load, `errors` counts failed insert attempts, `operations` counts stored records and `error_pct` is the share of failed attempts among all attempts. Version 0.23.0 and later repeat a failed insert up to `test.load_retries` times, about 3 seconds apart. The interval rates and `ops_mean` include these waits. The insert latency covers each successful attempt on its own and excludes failed attempts and waits. The stock YCSB retry stores empty fields, because the first attempt consumes the generated values. The `dbmetron.Load` workload rewinds them before every attempt.

In timed phases of `result.phases`, `ops_mean` and `ops_min` are the arithmetic mean and minimum of the interval rates. A completed run can contain failed operations. Check `errors` and `error_pct`, and `errors.log` for the details.

**Reading p99.** The field `read_p99_median_ms` is the median of the interval read p99 values. The field `read_p99_worst_ms` is their maximum. The same rules apply to updates, inserts, scans and read-modify-write transactions. YCSB reports the read and update steps of a read-modify-write transaction alongside its combined latency. Count the transaction once when checking throughput. A scan is one operation regardless of the number of records it returns. For example, interval p99 values of 4, 7, and 19 ms produce a median of 7 ms and a maximum of 19 ms. Computing a percentile for the full phase requires raw observations or compatible histograms.

## Standalone host recording and managed joins

In v0.4.0, `kind=recording` uses the `observe` phase and records all saved nodes. It is suitable for measuring an external client or an idle system. `kind=join` uses the `transition` phase and includes the active members and joining host. Timing starts after the image is staged. Both kinds generate `run.json` and `resources.csv` without YCSB latency or throughput data.

Each live card plots up to 60 recent samples. CPU and RAM use a 0–100% range. Network charts scale to the recent maximum for each direction on each host. Use the numeric rates for cross-host comparisons. The full CSV retains all measured intervals. A host error appears in `result.monitor_warnings` and leaves other streams running. Check this field even when `complete` is true.

## Environment snapshot

The controller captures `environment.json` once before measurement, outside the timed sampling windows. The top-level fields are `schema_version`, `run_id`, `dbmetron_version`, `captured_utc`, `kind`, `connection_mode` and `nodes`. The UTC timestamp marks the beginning of collection. Host queries run in small parallel batches. Join the per-host entries to `resources.csv` by run ID, node and IP address.

| Node field | Interpretation |
| --- | --- |
| `node`, `ip` | Registered name and address |
| `database` | Engine, database name, observed or previously verified version, configured version when managed, host ID, datacenter and Docker image when available |
| `status` | `collected`, `ssh_disabled` or `unavailable`. Collection can still include null fields. |
| `hardware.cpu` | Model and architecture, visible physical cores and logical CPUs, sampled and maximum frequency in MHz |
| `hardware.ram_total_bytes` | Total visible Linux memory in bytes |
| `hardware.storage` | Visible devices with byte capacities and reported types. The source is lsblk or a limited /proc/partitions fallback. The managed data filesystem includes total and available bytes when accessible. |
| `hardware.network` | Interface matching the configured address, MTU and reported link speed in Mbit/s |
| `hardware.os`, `hardware.python_version` | Distribution, OS version, kernel and Python runtime |
| `hardware.virtualization` | Detected physical, VM, container or unknown environment and virtualization technology when available |
| `hardware.ntp_synchronized` | The synchronization flag reported by timedatectl. Null means the state could not be established. |

A disk type describes the device exposed to Linux. An SSD indication is inferred from a non-rotating device. Link speed describes the interface, while RX and TX in the CSV measure observed traffic. A new node may only have a configured Cassandra version before its first startup. Earlier runs remain available without this file. The inventory excludes SSH usernames and key filenames. Review network addresses and device details before publishing.

## Resource measurements

The collector reads cumulative Linux counters approximately every five seconds and at phase boundaries. It computes rates from consecutive samples over the node's actual `interval_s`. It skips intervals shorter than 50 ms.

| Column | Meaning |
| --- | --- |
| `cpu_pct` | Busy time as a percentage of all logical CPU time from `/proc/stat`, excluding idle, I/O wait, and steal time |
| `iowait_pct`, `steal_pct` | Percentages of CPU time spent waiting for I/O and taken by the hypervisor |
| `ram_used_mib`, `ram_pct` | `MemTotal - MemAvailable` in MiB and as a percentage of total RAM |
| `node`, `ip` | Node identifier and configured IPv4 address. The IP column was added in v0.4.0. |
| `interface` | Network interface associated with the configured node IP |
| `rx_bytes`, `tx_bytes` | Bytes received and transmitted during the sample interval |
| `rx_mbps`, `tx_mbps` | Decimal Mbit/s, calculated as `bytes × 8 / interval_s / 1,000,000` |
| `container_cpu_cores` | Change in cgroup `usage_usec` divided by elapsed microseconds. A value of 1 represents one fully occupied core. |
| `container_ram_mib` | Cgroup `memory.current` in MiB, including memory cache charged to the cgroup |
| `disk_free_gb`, `disk_total_gb` | Free and total decimal GB of the filesystem that holds the Cassandra data. Several data disks are summed. Blank when the data directory was not found |

Host counters include other processes. Interface traffic includes YCSB, SSH, and unrelated transfers. During a managed transition, `network_gb` and `network_mb_s` describe the joining node's RX or the leaving node's TX in decimal GB and MB/s. These values include traffic beyond Cassandra streaming.

For each phase and node, `result.resources` contains time-weighted means, peaks, valid sample counts, and byte totals. A joining host is monitored before it joins. A departing host is monitored until the end of sampling. Check actual membership before aggregating hosts. When comparing hosts with different CPU counts, account for the number of logical processors represented by each host percentage.

## Data and disk space

The probe that already samples each node also reads the free space, using filesystem metadata only. It opens no extra connection and reads no files, so it also runs during the benchmark. `result.storage` keeps the values of the whole run.

| Field | Meaning |
| --- | --- |
| `dataset.target_gb` | Configured dataset size |
| `dataset.loaded_gb` | Records loaded in this run × 1,000 bytes. Null when an earlier dataset was reused |
| `dataset.inserted_gb` | Successful inserts after Load × 1,000 bytes, including warmup. Counted from YCSB intervals, so a last partial interval can be missing |
| `nodes.<name>.start` | Free bytes at the first sample of the run, after cleaning and calibration |
| `nodes.<name>.free`, `lowest`, `total` | Last and lowest free bytes, and the size of the filesystem |
| `nodes.<name>.data` | Last size of the live SSTables of the benchmark table over JMX. Excludes memtables and commit logs |

Dataset sizes are logical, before replication and compression. The difference between `start` and `free` includes commit logs, compaction and any other process on the same disk. Runs from earlier versions do not have these fields.

`ycsb` in `run.json` keeps the thread count, target rate, binding, Java heap and every property passed to each YCSB process, separately for `load`, `warmup` and `run`. With several dataset passes, `run` describes the last pass.

## YCSB machine

DBMetron samples the controller during Load and Run, also when SSH monitoring is off. It reads the counters locally with psutil on Linux and macOS, at the interval of the node samples and at phase changes. The samples are kept in `client.csv` and in `result.client`, apart from the nodes, so they never enter node totals or costs per operation.

| Column | Meaning |
| --- | --- |
| `cpu_pct` | Busy time of the whole machine as a percentage of all logical CPU time, excluding idle, I/O wait and steal time |
| `ycsb_cpu_cores` | CPU time of the YCSB process divided by elapsed time. A value of 1 represents one fully occupied core. Blank while the process starts or ends |
| `interface` | Interfaces on the routes to the nodes. Rates are summed when there are several |
| `rx_mbps`, `tx_mbps` | Decimal Mbit/s, including unrelated traffic on these interfaces |
| `link_mbps`, `link_pct` | Reported link speed, and the higher of RX and TX on the busiest interface as a share of it. Blank when the system reports no speed |

`result.client.<phase>.assessment` compares both sides using time-weighted means. A side counts as near its limit from 80%. For the client this covers CPU and link usage. For the nodes it covers CPU and the busiest disk.

| Code | Finding |
| --- | --- |
| `client` | Only the YCSB machine was near its limit. Throughput may describe the client |
| `nodes` | Only Cassandra nodes were near their limit |
| `both` | Both sides were near their limit |
| `target` | Neither side was near its limit and throughput reached at least 95% of the target rate |
| `open` | Neither side was near its limit |
| `headroom` | The YCSB machine had headroom and the nodes were not monitored |
| `stall` | The disk of a node was at least 90% busy with fewer than 10 completed operations per second in at least one sample. `disk_stall_s` in `result.resources` holds the length. Repeat the run after fixing the disk |
| `shared` | A node runs on the YCSB machine, so the limits cannot be separated |

The threshold is a screening rule. A mean can hide short peaks and a single saturated thread, and a network path can be slower than the local link. Confirm a suspected client limit by repeating the run with a second client machine.

## Volume and coverage protocol

The `load` phase begins after schema preparation and ends when the load process and its interval report finish. Its YCSB rate uses successful inserts divided by reported runtime. The host monitor restarts before Run, after any settling and cold restart. No startup or warmup report can be mistaken for an insert interval. Both CSV timelines use a common monotonic origin. The phase plots use relative seconds. The client duration, phase wall time and complete experiment elapsed time answer different questions.

**Full Dataset Coverage** uses ordered YCSB key names for load and read. An atomic, shared ticket counter allocates integers from 0 to N − 1. In sequential mode the ticket is the numeric key ID. Random mode maps it through a seeded permutation of the next power-of-two domain. Reversible xor shifts, addition and odd multiplication implement the permutation. Reapplying it until the result is in range restricts the permutation to the dataset. Memory use for key selection is independent of N. Concurrent requests can complete in a different order. The seed advances by one per pass and resets for every repetition.

A successful pass requires N issued tickets, N successful nonempty reads, N YCSB OK statuses and consistent operation totals. The metric `verified_records` counts verified visits across passes. With P passes, that value is N × P, while coverage remains 100%. The verification assumes an isolated table with no external writers. Failed runs are excluded from repetition estimates. Other modes measure the covered fraction instead of guaranteeing it, see [Research indicators](#research-indicators).

**Latency** uses observed time during Load. Positive Run targets use intended time. The controller extracts interval p95 from the YCSB HDR histogram logs by matching operation, count and p99. Missing values remain blank. The p99 and p99.9 values come from the corresponding status lines. Median and worst interval percentiles are reported for each phase. A final YCSB report provides overall p95, p99 and p99.9 for Load or a normally terminated count-based JVM. Multi-pass totals keep per-pass overall percentiles separate. No average of pass percentiles is presented as a pooled percentile.

**Disk I/O** includes all visible whole leaf devices on a host. Linux sector deltas use 512 bytes. Read and write MB/s use decimal megabytes. IOPS sums completed reads and writes per second. Await divides total read and write milliseconds by the number completed and stays blank for idle intervals. Utilization is the maximum device busy fraction during the interval. Reported means are duration-weighted. `devices` lists the sources. Where sysfs is hidden, the probe recognizes conventional whole-device names in `/proc/diskstats`. Other applications and the monitor itself can contribute to host counters.

**Cassandra and JVM** measurements use paired local JMX readings. Compaction tasks and compacted MiB cover the Cassandra node, including other tables. Pending tasks are point-in-time samples. GC totals sum collection counts and time across JVM collectors. Overlapping collectors can contribute to both totals. These values do not directly measure application pause time. Storage is the table's live SSTable size. It excludes other tables, snapshots and unflushed memtables. A final zero immediately after Load can be valid. A counter reset or missing reading omits the corresponding delta. The probe never requests GC, flush or compaction.

**Memory ratios** divide logical dataset bytes or the sum of live SSTable bytes by the sum of physical RAM bytes on participating hosts. The physical storage ratio includes replicas. Both ratios use host RAM, including on Docker deployments. They do not measure available page cache. The ratio charts place the mean ratio and performance at each size on numeric axes. Hold replication, consistency, concurrency, workload and monitoring policy constant. Watch for thermal drift and retained snapshots during ascending sweeps.

## Execution limits and normalized costs

Time-based and throughput sweep runs follow the phase protocol above. `operations` is the change in the YCSB cumulative transaction count in each window and `interval_s` is the change in reported seconds. Target rates are aggregate rates for all client threads. The operation ceiling for a timed YCSB process is two billion. An early process exit fails the measurement.

Operation-based and Hybrid runs launch a separate measured JVM with an explicit operation count. Hybrid adds YCSB's `maxexecutiontime`. A separate optional warmup JVM exercises the database first, so client caches are initialized again at measurement start. For workloads with inserts the warmup can affect the initial key population. Keep warmup consistent. Disable it for an exact fresh-dataset comparison. An automatic thread count above the operation budget is reduced to one worker per requested operation. Manual counts above that budget are rejected.

The controller reconciles the last cumulative count with the product of final YCSB throughput and runtime, rounded to the nearest transaction. The baseline uses the final throughput and reported runtime, including any shutdown overhead in that runtime. The last interval is adjusted to match that runtime. A Hybrid run reaching both limits is classified as `operations` when the full count was completed. Inspect `duration_s`, `operations`, `stop_reason` and the controller's total `elapsed_s` separately.

| Metric | Definition |
| --- | --- |
| `target_pct` | 100 × achieved throughput / requested ops/s for positive targets |
| `successful_ops_s` | (Reported transactions − failed calls) / measurement seconds |
| `error_pct` | 100 × failed calls / reported transactions |
| `cpu_s_per_million` | Total host busy CPU seconds × 1,000,000 / successful transactions |
| `ops_per_core` | Achieved ops/s / total logical CPUs on participating hosts |
| `bytes_per_op` | Sum of RX and TX bytes across participating interfaces / successful transactions |

For read-modify-write workloads with errors the number of failed transactions is ambiguous. Success-dependent fields and error percentage are omitted. Busy CPU seconds divide busy ticks by the host clock tick rate. Host totals include unrelated activity. A transfer between two monitored hosts can contribute at both endpoints. These costs exclude topology transitions and require every participating host, no host warning and phase duration agreement within the larger of one second and 10%. Missing CPU counters or network counter resets suppress the corresponding metric. The charts display up to 1,200 points per host and phase selection. Use the complete CSV for analysis.

## Research indicators

These values describe how representative a run is and how setups compare. They are saved in `result.phases`, shown in **Results** and exported to Excel. An indicator stays blank when its inputs are incomplete. Completed runs from earlier versions receive every indicator that their saved samples support when Results opens them, and their files are not changed.

| Field | Definition |
| --- | --- |
| `coverage_pct`, `unique_records` | 100 × distinct loaded records requested in the phase / loaded records |
| `dataset_ram_ratio` | Logical dataset bytes / total RAM bytes of the participating nodes |
| `cpu_s_per_million` | Busy CPU seconds of all nodes × 1,000,000 / successful operations |
| `bytes_per_op` | RX and TX bytes of all nodes / successful operations |
| `disk_bytes_per_op` | Bytes read and written on the disks of all nodes / successful operations. `disk_read_bytes_per_op` and `disk_write_bytes_per_op` hold the two parts |
| `steady_state_s` | Seconds from the first YCSB interval until throughput stays near its final level |
| `client_saturation_pct` | The higher of mean CPU use and mean link use of the YCSB machine |
| `node_imbalance_pct` | 100 × (highest / mean − 1) over the mean CPU use of the nodes |
| `node_imbalance_network_pct`, `node_imbalance_disk_pct`, `node_imbalance_storage_pct` | The same formula over network bytes, disk bytes and live SSTables |

**Coverage.** The YCSB extension marks each requested record in memory with one bit per loaded record, about 125 MB for 1,000 GB. Every phase starts with no marks, so records requested only during warmup do not count. Requests that fail count as requested. Records inserted during the run are outside the loaded dataset and do not count. Mixes with scans have no value, because only the database knows which records a scan returned. Version 0.24.0 and earlier measured coverage only for Full Dataset Coverage.

**Disk bytes** come from the host counters. Reads served from memory cost no disk bytes. Writes include commit logs, flushes, compaction and other processes, and a compaction may belong to operations of an earlier phase.

**Time to steady state** uses the interval throughput of startup, warmup and measurement in order. The final level is the median of the second half of the measured phase. The result is the first interval within 10% of that level from which all later moving medians of 5 intervals stay within it, so a single outlier later does not count as a change. A run that reaches the level only in the second half, or leaves it again, has no value and `steady_note` states the reason. The phase needs at least 12 intervals. The resolution is one reporting interval. The 10% band and the window are conventions of DBMetron, so report them with the result.

**Client saturation** has no value when a Cassandra node runs on the YCSB machine. A mean below 80% does not exclude a single saturated thread or a slow network path.

**Node imbalance** needs at least two nodes and samples from all of them. CPU use is relative to the cores of each node. A value of 0 means equal work, and 100 × (n − 1) means that one of n nodes did all of it.

### Comparisons between runs

**Results** compares completed runs without topology changes. Repetitions with the same settings and note are averaged first. Notes do not separate the setups of a comparison, and they appear next to each row. When calibration selected the threads, the thread counts may differ within a comparison. The Excel sheets **Protocol deviation** and **Scaling** contain the same values for the exported runs.

| Metric | Definition |
| --- | --- |
| Throughput deviation | 100 × (mean ops/s of the protocol / mean ops/s of the reference − 1) |
| p99 deviation | The same formula over the median interval p99 of each operation |
| Speedup | Mean ops/s on n nodes / mean ops/s on the smallest measured cluster |
| Scaling efficiency | 100 × speedup × nodes of the smallest cluster / n |

A protocol is an execution mode with its limit, warmup and key order. The reference is Time-based when available. Workload, distribution, dataset, target, nodes, replication, consistency and thread selection must match. Deviations between protocols can include a different warmup and dataset coverage, so read them together with `coverage_pct` and `steady_state_s`.

Speedup follows strong scaling. The dataset, workload, replication factor and protocol stay the same while the number of nodes changes. Runs with a target rate are excluded, because the target would hide the difference. Fixed thread counts can leave a larger cluster idle. Check `client_saturation_pct` before attributing low efficiency to Cassandra. With replication factor 1 on one node and 3 on three nodes the work per write changes, so those runs are not compared.

## Repeated measurements

A series keeps concurrency fixed, reloads the benchmark dataset and performs the selected start procedure for every repetition. Runs are ordered by ascending target. Use independent series and check for thermal, cache, storage and background activity trends before interpreting confidence intervals. Successive runs on a shared cluster may be correlated.

Each completed trial contributes one observation per available metric and phase, grouped by requested rate or dataset size. Node statistics group by IP and skip hosts with monitoring warnings. Each per-operation latency observation is a run's median interval p99. For each target and metric, the sample standard deviation uses the N − 1 denominator. The two-sided 95% interval for the mean is the sample mean ± the Student t critical value at 0.975 with N − 1 degrees of freedom times SD / √N. SD and interval bounds are blank at N = 1. **Results** applies the same estimate to all completed runs with matching conditions, including runs started separately. Treat the bounds as estimates under the independent-run assumption. Check error counts even in completed runs.

## Thread calibration

Calibration selects YCSB concurrency in ascending order with five repetitions per count during automatic calibration. Each trial starts a new YCSB process with no separate warmup or rate target. Record the mode and duration when comparing runs.

- **Fast** uses 100,000 records per load. **Standard** uses 100,000 records per logical GB. Each load writes a fresh table. Benchmark trials use the final successful table of the winning load count.
- **Research** uses 1,000,000 records per logical GB in one table. For N records and K planned load trials, trial i (starting at zero) covers keys from floor(i × N / K) up to, but excluding, floor((i + 1) × N / K). A `fill` row records any remaining range after early stopping, starting at the first unconfirmed key. A failed partial range may be rewritten. Fill throughput is excluded from ranking. The table grows during load calibration, so later samples can see different storage conditions. All benchmark trials use the complete table. Updates and cache state carry over between trials in every mode.

The saturation test compares each eligible median to the last median that met the configured gain. For example, at 3%, a reference of 10,000 ops/s requires at least 10,300 ops/s to reset the counter. Three consecutive misses stop escalation. A failed trial also stops escalation. The highest eligible median still wins even if its gain was smaller than the threshold. Early stopping can miss a later peak.

A single monotonic deadline covers both sweeps. The measured experiment, optional Cold start, process shutdown and cleanup have separate lifecycles. A timed-out calibration records `status=timed_out` and `complete=false`. Inspect the nested `calibration` object for an automatic run or the root object for standalone calibration. The `options` fields include `mode`, `records`, `seconds`, `timeout_minutes` and `saturation_pct`. The elapsed duration includes cleanup and `sweep_elapsed_s` ends before cleanup.

On timeout, rank load and benchmark independently by median throughput from completed successful trials. A count with fewer than five successes remains eligible unless a trial actually failed. A timeout interruption is excluded. Ties favor fewer threads. The calibration object's `result.selection` records `threads`, `samples` and `source` for each phase. A measured choice also includes `ops` and `p99_ms`. A phase without an eligible count uses its configured value with `source=configured` and zero samples. Report partial sample sizes and fallback use when comparing runs.

After verified cleanup, an automatic run continues with the selected pair. The parent experiment can complete successfully even with a timed-out calibration. Standalone calibration ends after recording the selection. Manual experiments use `test.load_threads` and `test.threads` directly and skip the sweep.

`calibration.csv` records phase, thread count, repetition, table, Research key range (`insertstart`, `insertcount`), success, operations per second, p99 in milliseconds, operation count, elapsed seconds and failure reason. Throughput comes from YCSB's final overall report. Load latency uses INSERT p99. Benchmark latency uses the largest reported p99 among the active operations, including the component calls of a read-modify-write transaction. The summary shows the worst trial p99 for each eligible count. These values are not a pooled percentile.

The highest median throughput among counts that completed all repetitions successfully wins each phase. Ties favor fewer threads. No latency threshold enters the ranking. Check for client saturation and confirm the selected counts in a full experiment with host monitoring and representative warmup. Keep pilot and experiment results separate.

## Comparing runs

- Keep hardware, topology, logical data size, operation mix, key distribution, thread counts, target, phase durations, and warmup policy consistent unless deliberately varying them.
- Record database and image versions, compression, replication, consistency, and durability guarantees. Similar options across engines may have different semantics.
- Record whether cold start was enabled. Keep the candidate range, sample size, duration and calibration policy constant and report both chosen thread counts.
- Repeat each condition, vary the order of experiments, and verify that the controller has enough CPU and network capacity to generate the intended load.

[Back to README](../README.md) · [Adapter development guide](adapters.md)

## Monitoring validation

The controller creates `monitoring_validation.json` for each Cassandra trial. Its `run_id` joins to `run.json`. The top-level `passed` value covers the recorded checks only. Also check `complete` in the run metadata before including a trial in analysis.

| Stage | Evidence |
| --- | --- |
| preflight | Two samples from every active node before reset. Local JMX reads the existing `system.local` table. |
| before Load and before Run | Strict mode repeats the paired check against the actual benchmark table. Run verification follows any cold restart. |
| Load samples and Run samples | Strict mode counts resource rows by node, detects missing fields and checks the monitor for interruption. Run refers to the measured baseline. |

An IP connection must match the saved CQL host ID. Duplicate JMX identities fail validation. A zero delta for garbage collection, compaction, disk or network activity is valid. Disk await is undefined without completed operations, so it is excluded from mandatory fields. Optional cgroup counters are also excluded. The initial storage reading validates access and has no role in the benchmark's dataset size or throughput calculations.

The validation checks instrumentation availability and completeness. It does not certify cluster health, statistical significance, workload success or experimental comparability. Use the same monitoring policy across compared runs. Sampling and starting a temporary Java process consume host resources. Preflight sampling stays outside measured YCSB windows.

## JMX timelines and Excel

The Monitor uses the same deltas and gauges as each row written to `resources.csv`. It does not poll the JVM again. Live history is bounded to 120 samples for each node and phase. A new measured Run keeps the preceding Load window available within that trial. Switching to another sweep point or repetition clears the window.

- The time origin is the earliest interval start in the phase across the nodes. The plotted timestamp is the end of each interval. Selecting one IP preserves the time origin.
- `gc_count`, `gc_ms`, `compactions` and `compacted_mib` are interval deltas. Intervals can differ in length at boundaries. Check `interval_s` before comparing magnitudes. Summary bars use phase totals for complete counters.
- `pending_compactions`, `storage_mib` and `storage_ram_pct` are gauges. The storage ratio describes live SSTable size relative to total RAM and does not measure cache occupancy.
- Each saved curve contains at most 1,200 evenly indexed observations, including the first and last. Downsampling can omit brief spikes or gaps. Use the complete **Host samples** worksheet or CSV for numerical analysis. The Excel JMX charts and Results share this selection and match hosts by IP. Unavailable observations are blank, and measured zeroes are numeric.

## Bottleneck analysis

The diagnostic timeline pairs YCSB and node samples by their controller-side monotonic timestamps. The two windows must overlap for more than half of **each** duration. Each host sample can be used once. Phases and IPs remain separate. The horizontal origin matches the first node interval start in the phase. The controller timestamps a YCSB report when it arrives, so buffering, SSH delay and collection jitter limit the precision. The combined view displays the matched node reading at the YCSB interval end. A gap means the field or a matching interval was unavailable.

For each operation with p99 data, the reference is the median throughput and the median interval p99 over eligible workload intervals in that phase. Boundary intervals and intervals missing that operation's p99 are excluded. If there are no p99 readings at all, throughput alone is used. **Slow** means throughput at or below 80% of its positive median or p99 at or above 150% of its positive median. Remaining eligible intervals are the reference group.

| Signal | Screening rule |
| --- | --- |
| JVM GC | Collection time at least 2% of the matched host interval |
| Heap | Used heap at least 85% of the JVM maximum |
| Compaction backlog | At least one pending task |
| Compaction activity | Compacted bytes increased or a task completed, evaluated separately |
| CPU or RAM | Host usage at least 90%, evaluated separately |
| Disk | Busiest device utilization at least 90% or average await at least 20 ms, evaluated separately |
| Network | Higher of RX and TX at least 90% of the reported link speed for the same interface |

For each signal, DBMetron requires at least eight observed pairs, at least two slow intervals and at least three reference intervals. A candidate needs at least two slow hits, a hit rate of at least 50% during slow intervals and an excess of at least 30 percentage points over the reference hit rate. Missing values count in neither denominator. A signal present throughout a trial may constrain capacity without distinguishing slow intervals.

These are exploratory thresholds. They do not estimate causal effects, significance, or a lagged relationship. GC collection time can include concurrent work and does not measure stop-the-world pauses directly. Compactions may involve other tables. Host activity can include unrelated tasks. Interface speed may describe a virtual device. Compare operating conditions, GC logs, request errors, client headroom and repeat trials before attributing a slowdown.

The JVM probe reads the platform MemoryMXBean through the existing local JMX connection. Negative or unavailable sizes stay blank. Heap percentage requires a positive maximum. Earlier archives can still show the other tracks. Analysis uses the latest 120 intervals per source while live and all eligible intervals for saved evidence. Only the displayed historical timeline is reduced to at most 1,200 points per node.

## Stability checks and failed attempts

An additional check does not become a sixth ranking sample. The five-trial median ranks thread counts. Verification uses a separate continuous YCSB process for each candidate and phase. DBMetron excludes sub-interval tails, rejects reported stalls and ignores the first positive startup interval when four or more full intervals are present. It compares medians over the first and last thirds of the remaining series, with the window length rounded down. Fewer than three intervals provide no drift estimate. Completing an entire small dataset can still pass a Load check. Record the observed duration when interpreting this result.

Failed Load and Run attempts retain their own resource samples. A lost SSH probe reconnects after 5 seconds, then at growing intervals of up to a minute. The host keeps its monitoring warning, because samples are missing. For an observed failure, the diagnostic summary uses up to eight same-phase node samples overlapping the interval from 20 seconds before the first reported error to five seconds after it. Without a timestamp it takes the last available samples in that phase. Values are peaks, including GC milliseconds per interval and pending compaction counts. Missing measurements remain blank. Signal thresholds follow the bottleneck analysis above, without its minimum sample requirement. A peak is descriptive evidence only. Server log summaries span the observed phase and can include unrelated work.

Strict experiments lock the chosen pair before Load. Failed attempts stop the series. In standard mode, opt-in recovery creates separate attempts. A retry lowers the Load threads for that run only. Check the effective counts and retry ancestry in Results or the Runs sheet before pooling any trials. Successful recovery may introduce selection bias. Report failure rates as well as completed-run performance.
