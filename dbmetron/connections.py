"""A saved list of database endpoints is independent of managed cluster state."""

import ipaddress
import re
import secrets

from .settings import DATA, LabError, Store, integer, read_json, ssh_options, write_json


def addresses(raw):
    if isinstance(raw, str):
        raw = [part for part in re.split(r"[,;\s]+", raw.strip()) if part]
    if not isinstance(raw, list) or not raw:
        raise LabError("Enter at least one node IPv4 address.")
    result = []
    for value in raw:
        try:
            ip = ipaddress.IPv4Address(str(value).strip())
            if ip.is_unspecified or ip.is_multicast or int(ip) == 2**32 - 1:
                raise ValueError()
        except ValueError:
            raise LabError(f"Invalid node address • {str(value)[:60]}") from None
        if str(ip) in result:
            raise LabError(f"The IP address {ip} appears more than once.")
        result.append(str(ip))
    return result


class IPStore(Store):
    """Only store endpoints after a successful database handshake on every address."""

    def __init__(self, db, root=DATA):
        super().__init__(db, root)
        self.mode = "ip"
        self.job_key = db.key + ".ip"
        self.home = self.home / "ip"
        self.home.mkdir(exist_ok=True)
        self.node_fields = {}
        self.test_fields["gb"] = {**self.test_fields["gb"], "default": 1}
        self.test_fields["workload"] = {**self.test_fields["workload"], "default": "C"}
        self.test_fields["target"] = {**self.test_fields["target"], "default": 250}
        self.test_fields["threads"] = {**self.test_fields["threads"], "default": 8}
        self.test_fields["load_threads"] = {
            **self.test_fields["load_threads"],
            "default": 16,
        }

    def config(self):
        return read_json(
            self.home / "config.json",
            dict(
                engine=self.db.key,
                cluster={"port": self.db.default_port, "ssh_user": ""},
                nodes=[],
                profile=None,
            ),
        )

    def identity(self, config):
        return sorted(n["host_id"] for n in config["nodes"])

    def state(self):
        cfg = self.config()
        state = read_json(self.home / "state.json", {})
        return dict(
            active=[n["name"] for n in cfg["nodes"]],
            stopped=False,
            dataset=state.get("dataset")
            if state.get("identity") == self.identity(cfg)
            else None,
            profile=cfg["profile"],
        )

    def update(self, **changes):
        if set(changes) != {"dataset"}:
            raise LabError("DBMetron cannot manage external nodes in IP mode.")
        write_json(
            self.home / "state.json",
            dict(identity=self.identity(self.config()), **changes),
        )

    def endpoints(self, data):
        ips = addresses(data.get("ips"))
        port = integer(data.get("port", self.db.default_port), 1, 65535, "Port")
        user = str(data.get("ssh_user", "")).strip()
        if user and not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
            raise LabError("Invalid SSH username.")
        users = data.get("ssh_users", {})
        if (
            not isinstance(users, dict)
            or (users and not user)
            or any(
                ip not in ips
                or not isinstance(login, str)
                or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", login)
                for ip, login in users.items()
            )
        ):
            raise LabError("Invalid per-node SSH username or address.")
        options = ssh_options(data) if user else {}
        return [
            dict(name=ip, ip=ip, port=port, user=users.get(ip, user), **options)
            for ip in ips
        ]

    def save(self, data):
        nodes = self.endpoints(data)
        user = str(data.get("ssh_user", "")).strip()
        port = nodes[0]["port"]
        info = self.db.identify(nodes)
        for node, details in zip(nodes, info, strict=True):
            node.update(details)
        if user:
            from .metrics import Stream

            for n in nodes:
                stream = None
                try:
                    stream = Stream(n, "")
                    stream.sample()
                except Exception as exc:
                    raise LabError(
                        f"{n['ip']} • Could not collect host metrics over SSH. Check your SSH key or disable host monitoring. {exc}"
                    ) from exc
                finally:
                    if stream:
                        stream.close()
        cfg = dict(
            engine=self.db.key,
            cluster=dict(
                name=info[0]["cluster_name"],
                port=port,
                ssh_user=user,
                **(ssh_options(data) if user else {}),
            ),
            nodes=nodes,
            profile=secrets.token_hex(12),
        )
        write_json(self.home / "config.json", cfg)
        return cfg

    def test(self, data):
        cfg = self.config()
        if not cfg["nodes"]:
            raise LabError("Connect to the nodes by IP in Infrastructure first.")
        if data.get("profile") != cfg["profile"]:
            raise LabError(
                "The connection profile changed in another window. Refresh the page."
            )
        return self.db.select_dataset(super().test(data), self.state()["dataset"] or {})
