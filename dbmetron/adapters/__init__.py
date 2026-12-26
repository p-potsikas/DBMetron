"""Register trusted implementations here. Never load code named by an HTTP client."""

from .cassandra import Cassandra

ADAPTERS = {adapter.key: adapter for adapter in (Cassandra(),)}
DEFAULT = next(iter(ADAPTERS))
