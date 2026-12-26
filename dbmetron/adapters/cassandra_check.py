"""Read-only Cassandra evidence, independent of Python and CQL availability."""

CHECK = r"""
native=unknown
printf 'cassandra_version=%s\n' "$(dpkg-query -W -f='${Version}' cassandra 2>/dev/null)"
if [ -x /opt/dbmetron-cassandra/bin/cassandra ]; then
    echo cassandra_version=5.0.9
    native=installed
fi
if command -v cassandra >/dev/null 2>&1 || [ -x /usr/sbin/cassandra ] ||
   [ -x /opt/cassandra/bin/cassandra ] ||
   { [ -n "${CASSANDRA_HOME:-}" ] && [ -x "$CASSANDRA_HOME/bin/cassandra" ]; } ||
   [ "$(dpkg-query -W -f='${Status}' cassandra 2>/dev/null)" = "install ok installed" ] ||
   rpm -q cassandra >/dev/null 2>&1; then native=installed; fi
case "$(systemctl is-active cassandra.service 2>/dev/null)" in
  active) native=active ;;
  inactive|failed) if [ "$native" = installed ] || [ "$(systemctl show cassandra.service -p LoadState --value 2>/dev/null)" = loaded ]; then native=inactive; fi ;;
esac
docker_state=none
if command -v docker >/dev/null 2>&1; then
  echo docker_cli=yes
  if containers=$(docker --host=unix:///var/run/docker.sock ps -a --no-trunc --format '{{.Names}} {{.Image}} {{.State}} {{.ID}}' 2>/dev/null); then
    printf '%s\n' "$containers" | awk '$1=="dbmetron-cassandra" || $1=="cassbench" || $2 ~ /(^|\/)cassandra([:@]|$)/ { print "container_id=" $4; if ($2 ~ /cassandra:[0-9]/) {sub(/^.*:/,"",$2);print "cassandra_version=" $2} }'
    docker_state=$(printf '%s\n' "$containers" | awk '
      $1=="dbmetron-cassandra" || $1=="cassbench" || $2 ~ /(^|\/)cassandra([:@]|$)/ {
          if ($3=="running") {print "running"; found=1; exit}
          seen=1
      } END {if (!found && seen) print "stopped"}')
  else docker_state=unavailable; fi
fi
if [ -f /etc/dbmetron-cassandra-container ]; then
  echo docker_root=yes
  printf 'container_id=%s\n' "$(cat /etc/dbmetron-cassandra-container 2>/dev/null)"
  echo cassandra_version=5.0.9
  if [ "$docker_state" = unavailable ]; then docker_state=managed; fi
fi
if [ "$docker_state" != running ] && [ "$docker_state" != managed ] && ps -eo args= 2>/dev/null | grep -q '[o]rg.apache.cassandra.service.CassandraDaemon'; then native=active; fi
printf 'cassandra=%s\ncassandra_docker=%s\n' "$native" "$docker_state"
"""


def status(values):
    native = values.get("cassandra")
    docker = values.get("cassandra_docker")
    if docker == "managed":
        return "Installed in Docker · sudo required"
    if docker == "running":
        return "Running in Docker"
    if native == "active":
        return "Running"
    if native == "inactive":
        return "Installed · service inactive"
    if native == "installed":
        return "Installed · runtime unconfirmed"
    if docker == "stopped":
        return "Docker container inactive"
    if docker == "unavailable":
        return "Unknown · Docker inaccessible"
    return "Not detected"
