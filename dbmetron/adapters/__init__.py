"""Register trusted implementations here. Never load code named by an HTTP client."""

from .cassandra import Cassandra
from .cassandra_ip import ExistingCassandra

ADAPTERS = {adapter.key: adapter for adapter in (Cassandra(),)}
DEFAULT = next(iter(ADAPTERS))

IP_ADAPTERS = {ExistingCassandra.key: ExistingCassandra()}
