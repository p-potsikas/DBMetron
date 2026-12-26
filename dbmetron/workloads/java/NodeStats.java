package dbmetron;

import java.lang.management.ManagementFactory;
import java.lang.management.GarbageCollectorMXBean;
import java.io.BufferedReader;
import java.io.InputStreamReader;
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
    public static void main(String[] args) throws Exception {
        if (!args[0].matches("ycsb|dbmetron_[a-f0-9]{16}")) throw new IllegalArgumentException();
        String table = "type=Table,keyspace=" + args[0] + ",scope=usertable,name=";
        String url = "service:jmx:rmi:///jndi/rmi://127.0.0.1:7199/jmxrmi";
        try (JMXConnector client = JMXConnectorFactory.connect(new JMXServiceURL(url))) {
            MBeanServerConnection connection = client.getMBeanServerConnection();
            var gcs = ManagementFactory.getPlatformMXBeans(connection, GarbageCollectorMXBean.class);
            var input = new BufferedReader(new InputStreamReader(System.in));
            while (input.readLine() != null) {
                long count = 0, millis = 0;
                for (GarbageCollectorMXBean gc : gcs) {
                    count += gc.getCollectionCount();
                    millis += gc.getCollectionTime();
                }
                System.out.println(count + " " + millis + " " +
                    metric(connection, "type=Compaction,name=CompletedTasks", "Value") + " " +
                    metric(connection, "type=Compaction,name=PendingTasks", "Value") + " " +
                    metric(connection, table + "LiveDiskSpaceUsed", "Count") + " " +
                    metric(connection, "type=Compaction,name=BytesCompacted", "Count"));
            }
        }
    }
}
