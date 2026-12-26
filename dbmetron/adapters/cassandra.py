"""Apache Cassandra on Docker. All CQL, nodetool and binding settings live here."""

import json
import os
import re
import shlex
import time
from typing import ClassVar

from ..job import JOB
from ..remote import sh
from ..settings import LabError, choice, flag, number, string
from .base import Adapter

NAME = "cassbench"  # Preserve the existing container and data directory on each node.
READY = "Starting listening for CQL clients"
STREAM_FAIL = "Some data streaming failed"


def folder(node):
    return f"{node['data_dir']}/{NAME}"


def nodetool(node, args, timeout=120, check=True):
    return sh(node, f"docker exec {NAME} nodetool {args}", timeout, check)


def dir_empty(n):
    d = folder(n)
    return not sh(
        n,
        f"test ! -L {d} && (test ! -e {d} || find {d} -mindepth 1 -maxdepth 1 -print -quit)",
    ).strip()


def launch(n, seed, c):
    d = folder(n)
    sh(n, f"test -d {n['data_dir']} && test ! -L {d}")
    sh(n, f"docker exec {NAME} nodetool drain", 180, check=False)
    sh(n, f"docker rm -f {NAME}", 60, check=False)
    env = {
        "CASSANDRA_CLUSTER_NAME": c["name"],
        "CASSANDRA_SEEDS": seed["ip"],
        "CASSANDRA_LISTEN_ADDRESS": n["ip"],
        "CASSANDRA_BROADCAST_ADDRESS": n["ip"],
        "CASSANDRA_NUM_TOKENS": c["num_tokens"],
        "MAX_HEAP_SIZE": f"{n['heap_gb']}G",
    }
    envs = " ".join(f"-e {k}={v}" for k, v in env.items())
    sh(
        n,
        f"docker run -d --name {NAME} --network host --cpuset-cpus={n['cpus']} "
        f"--memory={n['mem_gb']}g --memory-swap={n['mem_gb']}g "
        f"--ulimit nofile=1048576:1048576 --ulimit memlock=-1:-1 "
        f"-v {d}:/var/lib/cassandra {envs} cassandra:{c['version']}",
        1800,
    )


def wait_ready(n, timeout):
    """Ελαφρύς έλεγχος από τα logs, για να μην επιβαρύνει τη μέτρηση."""
    end = time.monotonic() + timeout
    q = (
        f"docker inspect -f '{{{{.State.Running}}}}' {NAME}; "
        f"docker logs {NAME} 2>&1 | grep -m1 -oE '{READY}|{STREAM_FAIL}'"
    )
    while time.monotonic() < end:
        out = sh(n, q, 60, check=False)
        if STREAM_FAIL in out:
            raise LabError(f"{n['name']}: απέτυχε το streaming, δες docker logs {NAME}")
        if READY in out and "true" in out:
            return
        if "true" not in out:
            tail = sh(n, f"docker logs --tail 8 {NAME} 2>&1", 30, check=False)
            raise LabError(f"{n['name']}: ο container σταμάτησε.\n{tail[-700:]}")
        JOB.sleep(3)
    raise LabError(f"{n['name']}: δεν ήταν έτοιμος σε {timeout} s")


def throttle(n, cluster):
    m = cluster["stream_mib"]
    nodetool(n, f"setstreamthroughput -m {m}")
    nodetool(n, f"setstreamthroughput -e {m}")  # zero-copy, ξεχωριστό όριο


def compactions(n):
    out = nodetool(n, "compactionstats")
    m = re.search(r"pending tasks[ \t]*:?[ \t]*(\d+)", out, re.IGNORECASE)
    if not m:
        raise LabError(
            f"{n['name']} • άγνωστη μορφή nodetool compactionstats: {out[:210]}"
        )
    return int(m.group(1))


def wait_compactions(nodes, timeout=14400):
    end, last = time.monotonic() + timeout, None
    while time.monotonic() < end:
        c = {n["name"]: compactions(n) for n in nodes}
        if all(v == 0 for v in c.values()):
            return
        if c != last:
            JOB.say(
                "Compactions σε εκκρεμότητα: "
                + ", ".join(f"{k}={v}" for k, v in c.items())
            )
            last = c
        JOB.sleep(10)
    raise LabError("Οι compactions δεν τελείωσαν στον χρόνο που δόθηκε")


class Cassandra(Adapter):
    key = "cassandra"
    label = "Apache Cassandra"
    binding = (
        os.environ.get("DBMETRON_YCSB_DB")
        or os.environ.get("LAB_YCSB_DB")
        or "site.ycsb.db.CassandraCQLClient"
    )
    container = NAME
    legacy_layout = True
    seed = True
    hint = "Ο πρώτος κόμβος είναι ο seed. Τα δεδομένα αποθηκεύονται στον υποφάκελο cassbench."
    cluster_fields: ClassVar[dict] = {
        "name": string("Όνομα cluster", "rebalance", r"[A-Za-z0-9_-]{1,40}"),
        "version": string("Έκδοση Cassandra", "5.0", r"[0-9][A-Za-z0-9._-]{0,30}"),
        "num_tokens": number("Tokens ανά κόμβο", 16, 1, 256),
        "stream_mib": number("Streaming (MiB/s, 0 = χωρίς όριο)", 24, 0, 10000),
    }
    node_fields: ClassVar[dict] = {"heap_gb": number("Heap (GiB)", 8, 1, 128)}
    test_fields: ClassVar[dict] = {
        "rf": number("Replication factor", 1, 1, 5),
        "cl": choice("Consistency", "ONE", {k: k for k in ("ONE", "QUORUM", "ALL")}),
        "compression": flag("Συμπίεση LZ4"),
        "cleanup": flag("Cleanup μετά την προσθήκη", True),
    }
    actions: ClassVar[dict] = {
        "none": "Χωρίς αλλαγή",
        "add": "Προσθήκη κόμβου",
        "remove": "Αφαίρεση κόμβου",
    }
    dataset_fields = ("gb", "rf", "compression")

    def validate_node(self, node):
        if node["heap_gb"] >= node["mem_gb"]:
            raise LabError(
                f"{node['name']} • το heap πρέπει να είναι μικρότερο από τη RAM"
            )

    def validate_test(self, test, active):
        if test["action"] == "remove" and test["node"] == active[0]:
            raise LabError("Ο πρώτος κόμβος είναι ο seed. Διάλεξε άλλον.")
        if len(active) - (test["action"] == "remove") < test["rf"]:
            raise LabError(
                f"RF={test['rf']} απαιτεί τουλάχιστον {test['rf']} κόμβους σε κάθε φάση"
            )

    def estimate(self, t, count):
        size = t["gb"] * t["rf"]
        msg = f"Περίπου {size / count:.2f} GB ανά κόμβο πριν από συμπίεση και overhead."
        if t["action"] != "none":
            moved = size / (count + (t["action"] == "add"))
            msg += f" Θεωρητική μετακίνηση {moved:.2f} GB με ομοιόμορφη κατανομή."
        return msg

    launch = staticmethod(launch)
    ready = staticmethod(wait_ready)
    tune = staticmethod(throttle)
    settle = staticmethod(wait_compactions)

    def image(self, node):
        return sh(node, "docker inspect -f '{{.Image}}' " + NAME).strip()

    def status(self, node):
        return nodetool(node, "status")

    def preflight(self, nodes, test, status):
        # Lab clusters advertise the same IPv4 address used by the SSH client.
        actual = dict(
            (ip, state)
            for state, ip in re.findall(
                r"^\s*([UD][NLJM])\s+([0-9.]+)\s+", status, re.MULTILINE
            )
        )
        if actual != {n["ip"]: "UN" for n in nodes}:
            raise LabError(
                "Η σύνθεση δεν συμφωνεί με το nodetool status. Έλεγξε ότι όλα τα μέλη εμφανίζονται ως UN."
            )
        if test["action"] != "remove":
            return
        sql = "SELECT JSON keyspace_name, replication FROM system_schema.keyspaces;"
        response = sh(
            nodes[0], f"docker exec {NAME} cqlsh --no-color -e {shlex.quote(sql)}", 120
        )
        rows = [
            json.loads(line.strip())
            for line in response.splitlines()
            if line.strip().startswith("{")
        ]
        if not rows:
            raise LabError("Απέτυχε ο έλεγχος replication των keyspaces.")
        remaining = len(nodes) - 1
        for row in rows:
            name = row["keyspace_name"]
            # The requested RF for the benchmark itself was checked in validate_test.
            if name == "ycsb":
                continue
            strategy = row["replication"]
            if strategy.get("class", "").endswith("SimpleStrategy"):
                rf = int(strategy["replication_factor"].split("/")[0])
                if rf > remaining:
                    raise LabError(
                        f"Η αφαίρεση θα άφηνε {remaining} κόμβους. Το keyspace {name} απαιτεί RF={rf}. Ξεκίνα με τουλάχιστον {rf + 1} κόμβους."
                    )

    def stage(self, peer, cluster):
        if not dir_empty(peer):
            raise LabError(
                f"{peer['name']} • βρέθηκαν παλιά δεδομένα. Έλεγξε τον κόμβο πριν από καθαρισμό."
            )
        JOB.say(f"Λήψη image στον {peer['name']} πριν αρχίσει το πείραμα")
        sh(peer, f"docker pull -q cassandra:{cluster['version']}", 1800)

    def leave(self, peer):
        nodetool(peer, "decommission", 172800)

    def stop(self, node):
        nodetool(node, "drain", 300, check=False)
        sh(node, f"docker stop -t 60 {NAME}", 120)

    def wipe(self, n, cluster):
        path = folder(n)
        sh(n, f"test ! -L {path} && test -d {n['data_dir']}")
        sh(n, f"docker rm -f {NAME}", 60, check=False)
        if sh(n, f"test -d {path} && echo yes || true").strip() == "yes":
            sh(
                n,
                f"docker run --rm --user 0 --entrypoint find -v {path}:/w cassandra:{cluster['version']} "
                "/w -xdev -mindepth 1 -delete",
                1800,
            )

    def properties(self, nodes, t):
        return {
            "hosts": ",".join(n["ip"] for n in nodes),
            "cassandra.readconsistencylevel": t["cl"],
            "cassandra.writeconsistencylevel": t["cl"],
        }

    def prepare(self, nodes, t):
        n0 = nodes[0]
        JOB.say(f"Δημιουργία keyspace, RF={t['rf']}")
        comp = (
            "{'class':'LZ4Compressor'}" if t["compression"] else "{'enabled':'false'}"
        )
        fields = ", ".join(f"field{i} varchar" for i in range(10))

        def cql(q):
            sh(
                n0,
                f"docker exec {NAME} cqlsh --request-timeout=120 -e {shlex.quote(q)}",
                200,
            )

        need = t["gb"] * t["rf"] / len(nodes) * 2
        for n in nodes:
            out = sh(n, f"df -BG --output=avail {n['data_dir']} | tail -1")
            free = int(re.sub(r"\D", "", out) or 0)
            if free < need:
                raise LabError(
                    f"{n['name']}: ελεύθερα {free} GB, χρειάζονται περίπου {need:.0f} GB "
                    "(δεδομένα + χώρος για compaction)"
                )
        # Perform disk checks before replacing the benchmark keyspace.
        cql("DROP KEYSPACE IF EXISTS ycsb;")
        for n in nodes:
            nodetool(n, "clearsnapshot --all ycsb", check=False)
        cql(
            "CREATE KEYSPACE ycsb WITH replication = "
            f"{{'class':'SimpleStrategy','replication_factor':{t['rf']}}};"
        )
        cql(
            f"CREATE TABLE ycsb.usertable (y_id varchar PRIMARY KEY, {fields}) WITH compression = {comp};"
        )

    def loaded(self, nodes):
        for n in nodes:
            nodetool(n, "flush ycsb", 900)
        self.settle(nodes)

    def cleanup(self, nodes, test):
        if test["cleanup"] and test["action"] == "add":
            JOB.say("Cleanup στους αρχικούς κόμβους")
            start = time.monotonic()
            for n in nodes:
                nodetool(n, "cleanup ycsb", 86400)
            return {"cleanup_seconds": round(time.monotonic() - start, 2)}
        return {}
