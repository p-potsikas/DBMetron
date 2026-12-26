package dbmetron;

import java.io.File;
import org.HdrHistogram.HistogramLogReader;
import org.HdrHistogram.Histogram;

/** Recover interval p95 from the same HDR snapshots behind the YCSB status lines. */
public final class Intervals {
    public static void main(String[] args) throws Exception {
        for (String filename : args) {
            File file = new File(filename);
            HistogramLogReader source = new HistogramLogReader(file);
            Histogram histogram;
            while ((histogram = (Histogram) source.nextIntervalHistogram()) != null) {
                if (histogram.getTotalCount() == 0) continue;
                System.out.printf("%s %d %d %d%n", file.getName(), histogram.getTotalCount(),
                        histogram.getValueAtPercentile(99), histogram.getValueAtPercentile(95));
            }
        }
    }
}
