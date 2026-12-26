package dbmetron;

import java.util.HashMap;
import java.util.Map;
import java.util.Properties;
import java.util.concurrent.atomic.AtomicLong;
import site.ycsb.ByteIterator;
import site.ycsb.DB;
import site.ycsb.Status;
import site.ycsb.WorkloadException;
import site.ycsb.workloads.CoreWorkload;

/** One instance shared by all YCSB workers. Every ticket maps to one distinct loaded key. */
public final class Coverage extends CoreWorkload {
    private final AtomicLong issued = new AtomicLong();
    private final AtomicLong verified = new AtomicLong();
    private long size, seed;
    private String table;
    private boolean random;

    @Override public void init(Properties p) throws WorkloadException {
        super.init(p);
        size = Long.parseLong(p.getProperty("recordcount"));
        seed = Long.parseLong(p.getProperty("coverage.seed"));
        table = p.getProperty("table", "usertable");
        random = p.getProperty("coverage.order").equals("random");
    }

    // Each xor-shift, odd multiplication and addition is reversible modulo 2^k.
    // Cycle walking restricts the permutation to [0, size) without a shuffle array.
    public static long permutation(long ticket, long size, long seed) {
        if (size == 1) return 0;
        long mask = (Long.highestOneBit(size - 1) << 1) - 1;
        int shift = (64 - Long.numberOfLeadingZeros(mask) + 1) / 2;
        long x = ticket;
        do {
            x = (x + seed) & mask;
            x = ((x ^ (x >>> shift)) * 0x7feb352dL) & mask;
            x = ((x ^ (x >>> shift)) * 0x846ca68bL) & mask;
            x ^= x >>> shift;
        } while (x >= size);
        return x;
    }

    @Override public boolean doTransaction(DB db, Object state) {
        long ticket = issued.getAndIncrement();
        if (ticket >= size) throw new IllegalStateException("Exceeded the dataset size");
        long index = random ? permutation(ticket, size, seed) : ticket;
        Map<String, ByteIterator> row = new HashMap<>();
        Status status = db.read(table, buildKeyName(index), null, row);
        if (status.isOk() && !row.isEmpty()) verified.incrementAndGet();
        return true;
    }

    @Override public void cleanup() throws WorkloadException {
        System.out.println("[COVERAGE], Issued, " + issued.get());
        System.out.println("[COVERAGE], Verified, " + verified.get());
        super.cleanup();
    }
}
