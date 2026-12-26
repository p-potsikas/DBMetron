"""Contract for a database driven by the shared YCSB workload."""

from abc import ABC, abstractmethod
from typing import ClassVar

from ..settings import LabError


class Adapter(ABC):
    key: str
    label: str
    binding: str
    container: str
    legacy_layout = False
    cluster_fields: ClassVar[dict] = {}
    node_fields: ClassVar[dict] = {}
    test_fields: ClassVar[dict] = {}
    dataset_fields = ("gb",)
    actions: ClassVar[dict] = {"none": "No change"}
    hint = ""
    summary = ""
    supports_join = False
    load_warning = "Replace the benchmark dataset"
    identity_fields: ClassVar[dict] = {"version": "Version"}
    seed = False

    def validate_node(self, node):
        pass

    def validate_test(self, test, active):
        pass

    @abstractmethod
    def launch(self, node, seed, cluster): ...
    @abstractmethod
    def stop(self, node): ...
    @abstractmethod
    def status(self, node): ...
    @abstractmethod
    def wipe(self, node, cluster): ...
    @abstractmethod
    def prepare(self, nodes, test): ...
    @abstractmethod
    def properties(self, nodes, test): ...

    def preflight(self, nodes, test, status):
        """Check topology before staging or replacing any benchmark data."""
        pass

    def image(self, node):
        return None

    def ready(self, node, timeout):
        pass

    def tune(self, node, cluster):
        pass

    def settle(self, nodes):
        pass

    def loaded(self, nodes):
        self.settle(nodes)

    def stage(self, peer, cluster):
        raise LabError("This database does not support adding nodes.")

    def leave(self, peer):
        raise LabError("This database does not support removing nodes.")

    def cleanup(self, nodes, test):
        return {}

    def estimate(self, test, count):
        return ""


class EndpointAdapter(Adapter):
    """Connection contract for an existing cluster controlled by its operator."""

    container = ""
    protocol: str
    default_port: int
    namespace_label: str

    @abstractmethod
    def identify(self, nodes):
        """Return verified endpoint metadata in input order."""
        ...

    @abstractmethod
    def select_dataset(self, test, previous):
        """Select an isolated dataset, never trusting a name from a request."""
        ...

    def forbidden(self, *args, **kwargs):
        raise LabError("Cluster management is disabled in IP mode.")

    launch = stop = wipe = forbidden
