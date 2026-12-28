package dbmetron;

import java.util.concurrent.atomic.AtomicLongArray;
import site.ycsb.generator.NumberGenerator;

/**
 * Counts the distinct loaded records that a key chooser selects. One bit per record, so a dataset of
 * 1,000,000 records takes 125 kB. A record that is already marked costs one read and no write.
 */
public final class Access extends NumberGenerator {
    private final NumberGenerator source;
    private final AtomicLongArray bits;
    private final long size;

    public Access(NumberGenerator source, long size) {
        this.source = source;
        this.size = size;
        bits = new AtomicLongArray(Math.toIntExact((size + 63) >>> 6));
    }

    @Override public Number nextValue() {
        Number value = source.nextValue();
        mark(value.longValue());
        return value;
    }

    @Override public Number lastValue() { return source.lastValue(); }

    @Override public double mean() { return source.mean(); }

    /** Records inserted during the run lie past the loaded dataset and are not counted. */
    public void mark(long record) {
        if (record < 0 || record >= size) return;
        int word = (int) (record >>> 6);
        long bit = 1L << record;
        long seen = bits.get(word);
        while ((seen & bit) == 0 && !bits.compareAndSet(word, seen, seen | bit)) seen = bits.get(word);
    }

    /** Return the distinct records since the previous call and start again. */
    public long drain() {
        long count = 0;
        for (int i = 0; i < bits.length(); i++) {
            if (bits.get(i) != 0) count += Long.bitCount(bits.getAndSet(i, 0));
        }
        return count;
    }
}
