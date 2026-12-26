package dbmetron;

import java.lang.management.ManagementFactory;
import java.lang.management.MemoryUsage;
import javax.management.openmbean.CompositeData;
import java.lang.management.GarbageCollectorMXBean;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import javax.management.MBeanServerConnection;
import javax.management.ObjectName;
import javax.management.remote.JMXConnector;
import javax.management.remote.JMXConnectorFactory;
import javax.management.remote.JMXServiceURL;

/** Read-only, local JMX sampling. No GC reset, authentication change or remote listener. */
public final class NodeStats {
    private static String metric(MBeanServerConnection connection, String name, String attribute) {
        try {
            return connection.getAttribute(new ObjectName("org.apache.cassandra.metrics:" + name), attribute).toString();
        } catch (Exception e) {
            return "-";
        }
    }
    // Check listeners inside the same network namespace as Cassandra.
    private static boolean localOnly() throws IOException {
        boolean found = false;
        for (String file : new String[]{"/proc/net/tcp", "/proc/net/tcp6"}) {
            Path path = Path.of(file);
            if (Files.notExists(path)) continue;
            try (var reader = Files.newBufferedReader(path)) {
                String line;
                while ((line = reader.readLine()) != null) {
                    String[] fields = line.trim().split("\\s+", 5);
                    if (fields.length < 4 || !fields[3].equals("0A") || !fields[1].endsWith(":1C1F")) continue;
                    String address = fields[1].split(":")[0];
                    if (!address.equals("0100007F") && !address.equals("0000000000000000FFFF00000100007F")
                            && !address.equals("00000000000000000000000001000000")) return false;
                    found = true;
                }
            }
        }
        return found;
    }
    private static String heap(MBeanServerConnection connection, ObjectName memory) {
        try {
            var usage = MemoryUsage.from((CompositeData) connection.getAttribute(memory, "HeapMemoryUsage"));
            return usage.getUsed() + " " + usage.getCommitted() + " " + usage.getMax() + " " + usage.getInit();
        } catch (Exception denied) {
            return "- - - -";
        }
    }

    // Use the least free filesystem rather than double counting shared mounts.
    private static String freeSpace(MBeanServerConnection connection, ObjectName service) {
        try {
            String[] dirs = (String[]) connection.getAttribute(service, "AllDataFileLocations");
            long free = Long.MAX_VALUE;
            for (String dir : dirs) {
                Path p = Path.of(dir);
                if (!Files.isDirectory(p)) return "-";
                free = Math.min(free, Files.getFileStore(p).getUsableSpace());
            }
            return dirs.length == 0 ? "-" : Long.toString(free);
        } catch (Exception unavailable) {
            return "-";
        }
    }

    public static void main(String[] args) throws Exception {
        if (!args[0].matches("system|ycsb|dbmetron_[a-f0-9]{16}")) throw new IllegalArgumentException();
        if (!localOnly()) {
            System.out.println("listener-unavailable");
            return;
        }
        String table = "type=Table,keyspace=" + args[0] + ",scope=" +
            (args[0].equals("system") ? "local" : "usertable") + ",name=";
        String url = "service:jmx:rmi:///jndi/rmi://127.0.0.1:7199/jmxrmi";
        try (JMXConnector client = JMXConnectorFactory.connect(new JMXServiceURL(url))) {
            MBeanServerConnection connection = client.getMBeanServerConnection();
            ObjectName service = new ObjectName("org.apache.cassandra.db:type=StorageService");
            Object host = connection.getAttribute(service, "LocalHostId");
            Object version = connection.getAttribute(service, "ReleaseVersion");
            ObjectName memory = new ObjectName(ManagementFactory.MEMORY_MXBEAN_NAME);
            String free = args[0].equals("system") ? freeSpace(connection, service) : "-";
            var gcs = ManagementFactory.getPlatformMXBeans(connection, GarbageCollectorMXBean.class);
            var input = new BufferedReader(new InputStreamReader(System.in));
            while (input.readLine() != null) {
                long count = 0, millis = 0;
                boolean supported = !gcs.isEmpty();
                for (GarbageCollectorMXBean gc : gcs) {
                    long events = gc.getCollectionCount(), duration = gc.getCollectionTime();
                    supported &= events >= 0 && duration >= 0;
                    count += events;
                    millis += duration;
                }
                System.out.println((supported ? count + " " + millis : "- -") + " " +
                    metric(connection, "type=Compaction,name=CompletedTasks", "Value") + " " +
                    metric(connection, "type=Compaction,name=PendingTasks", "Value") + " " +
                    metric(connection, table + "LiveDiskSpaceUsed", "Count") + " " +
                    metric(connection, "type=Compaction,name=BytesCompacted", "Count") + " " + host + " " + version +
                    " " + heap(connection, memory) + " " + free);
            }
        } catch (SecurityException denied) {
            System.out.println("access-denied");
        }
    }
}
