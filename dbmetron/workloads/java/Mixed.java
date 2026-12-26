package dbmetron;

import java.util.Properties;
import site.ycsb.Client;
import site.ycsb.WorkloadException;
import site.ycsb.workloads.CoreWorkload;

/**
 * CoreWorkload sizes its Zipfian key space from the operation limit. A timed run has a very large
 * limit, so the same mix would follow a different key distribution in each execution mode.
 * Size the key space from the dataset instead. The client still applies the real limit.
 */
public final class Mixed extends CoreWorkload {
    @Override public void init(Properties p) throws WorkloadException {
        Properties sized = new Properties();
        for (String name : p.stringPropertyNames()) sized.setProperty(name, p.getProperty(name));
        sized.setProperty(Client.OPERATION_COUNT_PROPERTY, p.getProperty("dbmetron.keyspaceoperations"));
        super.init(sized);
    }
}
