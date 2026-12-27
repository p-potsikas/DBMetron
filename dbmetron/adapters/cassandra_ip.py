"""CQL-only operations for existing Cassandra clusters, with no node administration."""

import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from ..job import JOB, Cancelled
from ..settings import LabError
from .base import EndpointAdapter
from .cassandra import Cassandra


@contextmanager
def session(node):
    # Pin each health check to its actual IP. Another replica must not mask a dead endpoint.
    from cassandra.cluster import EXEC_PROFILE_DEFAULT, Cluster, ExecutionProfile
    from cassandra.policies import WhiteListRoundRobinPolicy

    ip = node["ip"]
    profile = ExecutionProfile(
        load_balancing_policy=WhiteListRoundRobinPolicy([ip]), request_timeout=10
    )
    db = Cluster(
        [ip],
        port=node["port"],
        connect_timeout=5,
        control_connection_timeout=6,
        protocol_version=4,
        execution_profiles={EXEC_PROFILE_DEFAULT: profile},
    )
    try:
        yield db.connect()
    except (LabError, Cancelled):
        raise
    except Exception as exc:
        raise LabError(f"{ip}:{node['port']} • CQL error. {str(exc)[:360]}") from exc
    finally:
        db.shutdown()


def snapshot_option(conn):
    """Cassandra 4.1 and later can drop a table without keeping a hidden snapshot of its data."""
    return bool(
        conn.execute(
            "SELECT column_name FROM system_schema.columns WHERE keyspace_name='system_schema' AND table_name='tables' AND column_name='allow_auto_snapshot'"
        ).one()
    )


def live_tables(node):
    """Table IDs in the node's schema, or nothing if CQL is down. IDs name the data folders."""
    try:
        with session({"port": 9042, **node}) as conn:
            host = conn.execute("SELECT host_id FROM system.local").one().host_id
            rows = conn.execute("SELECT id FROM system_schema.tables")
            return dict(live=[r.id.hex for r in rows], expected_host_id=str(host))
    except LabError:
        return dict(live=None)


def identify_one(node):
    with session(node) as conn:
        row = conn.execute(
            "SELECT cluster_name, host_id, release_version, data_center FROM system.local WHERE key='local'"
        ).one()
        peers = conn.execute("SELECT host_id FROM system.peers")
        return dict(
            cluster_name=row.cluster_name,
            host_id=str(row.host_id),
            version=row.release_version,
            datacenter=row.data_center,
            peers=[str(p.host_id) for p in peers if p.host_id],
        )


class ExistingCassandra(EndpointAdapter):
    key = Cassandra.key
    label = Cassandra.label
    binding = Cassandra.binding
    protocol = "CQL"
    summary = Cassandra.summary
    hint = "Use an isolated test cluster with CQL authentication and TLS disabled."
    identity_fields = {"version": "Cassandra version", "datacenter": "Datacenter"}
    namespace_label = "keyspace"
    default_port = 9042
    test_fields = {k: Cassandra.test_fields[k] for k in ("rf", "cl", "compression")}
    dataset_fields = (*Cassandra.dataset_fields, "keyspace")
    estimate = Cassandra.estimate

    def identify(self, nodes):
        with ThreadPoolExecutor(max_workers=4) as pool:
            info = list(pool.map(identify_one, nodes))
        ids = {n["host_id"] for n in info}
        if len(ids) != len(nodes):
            raise LabError(
                "More than one IP address points to the same Cassandra node."
            )
        if len({n["cluster_name"] for n in info}) != 1 or any(
            not ids.issubset({n["host_id"], *n["peers"]}) for n in info
        ):
            raise LabError(
                "The addresses do not belong to the same cluster. Check Cassandra cluster membership."
            )
        for n in info:
            n["known_nodes"] = len(set(n.pop("peers")) | {n["host_id"]})
        return info

    def validate_test(self, t, active):
        if t["rf"] > len(active):
            raise LabError(
                "The replication factor exceeds the number of registered nodes."
            )

    def status(self, node):
        result = identify_one(node)
        result.pop("peers")
        return result

    def preflight(self, nodes, test, status):
        for node, live in zip(nodes, self.identify(nodes), strict=True):
            if (
                node["host_id"] != live["host_id"]
                or node["cluster_name"] != live["cluster_name"]
            ):
                raise LabError(
                    f"{node['ip']} • The node identity has changed. Check the connection again."
                )

    def select_dataset(self, test, previous):
        reuse = not test["reload"] and all(
            previous.get(k) == test[k] for k in Cassandra.dataset_fields
        )
        keyspace = previous.get("keyspace") if reuse else None
        if not re.fullmatch(r"dbmetron_[a-f0-9]{16}", keyspace or ""):
            keyspace = "dbmetron_" + secrets.token_hex(8)
        return {**test, "keyspace": keyspace}

    def prepare(self, nodes, test):
        name = test["keyspace"]
        if not re.fullmatch(r"dbmetron_[a-f0-9]{16}", name):
            raise LabError("Invalid benchmark keyspace name.")
        JOB.say(f"Creating a separate benchmark keyspace named {name}")
        fields = ", ".join(f"field{i} varchar" for i in range(10))
        comp = (
            "{'class':'LZ4Compressor'}"
            if test["compression"]
            else "{'enabled':'false'}"
        )
        with session(nodes[0]) as conn:
            conn.execute(
                f"CREATE KEYSPACE {name} WITH replication = "
                f"{{'class':'SimpleStrategy','replication_factor':{test['rf']}}}",
                timeout=120,
            )
            conn.execute(
                f"CREATE TABLE {name}.usertable (y_id varchar PRIMARY KEY, {fields}) WITH compression = {comp}",
                timeout=120,
            )

    def properties(self, nodes, t):
        return {
            **Cassandra.properties(self, nodes, t),
            "port": nodes[0]["port"],
            "cassandra.keyspace": t["keyspace"],
        }
