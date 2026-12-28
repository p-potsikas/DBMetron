package dbmetron;

import java.io.IOException;
import java.util.Properties;
import site.ycsb.Client;
import site.ycsb.WorkloadException;
import site.ycsb.workloads.CoreWorkload;

/**
 * CoreWorkload sizes its Zipfian key space from the operation limit. A timed run has a very large
 * limit, so the same mix would follow a different key distribution in each execution mode.
 * Size the key space from the dataset instead. The client still applies the real limit.
 *
 * With dbmetron.access=true it also reports how many distinct loaded records were selected. The
 * controller sends one byte at each phase change. The final report covers what follows the last one.
 */
public final class Mixed extends CoreWorkload {
    private Access access;

    @Override public void init(Properties p) throws WorkloadException {
        Properties sized = new Properties();
        for (String name : p.stringPropertyNames()) sized.setProperty(name, p.getProperty(name));
        sized.setProperty(Client.OPERATION_COUNT_PROPERTY, p.getProperty("dbmetron.keyspaceoperations"));
        super.init(sized);
        if (Boolean.parseBoolean(p.getProperty("dbmetron.access"))) {
            access = new Access(keychooser, Long.parseLong(p.getProperty(Client.RECORD_COUNT_PROPERTY)));
            keychooser = access;
            Thread reader = new Thread(this::answer, "dbmetron-access");
            reader.setDaemon(true);
            reader.start();
        }
    }

    private void answer() {
        try {
            while (System.in.read() >= 0) report();
        } catch (IOException e) {
            // The controller closed the pipe. The benchmark itself does not depend on it.
        }
    }

    private synchronized void report() {
        System.out.println("[ACCESS], Unique, " + access.drain());
    }

    @Override public void cleanup() throws WorkloadException {
        if (access != null) report();
        super.cleanup();
    }
}
