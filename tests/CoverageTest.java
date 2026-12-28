import dbmetron.Access;
import dbmetron.Coverage;
import java.util.BitSet;
import java.util.concurrent.ThreadLocalRandom;

/** Exhaustively check representative domains, including boundaries around powers of two. */
public final class CoverageTest {
    public static void main(String[] args) throws Exception {
        for (long seed : new long[]{0, 42, 43, 2147483676L}) {
            for (int n : new int[]{1, 2, 3, 7, 16, 29, 1000, 65535, 65536, 65537, 1000000, 2000000}) {
                BitSet seen = new BitSet(n);
                for (int ticket = 0; ticket < n; ticket++) {
                    int key = (int) Coverage.permutation(ticket, n, seed);
                    if (key < 0 || key >= n || seen.get(key)) throw new AssertionError("Invalid key " + key);
                    seen.set(key);
                }
                if (seen.cardinality() != n) throw new AssertionError("Missing keys");
            }
            for (long i : new long[]{0, 1, 123456789, 1999999999}) {
                long key = Coverage.permutation(i, 2000000000L, seed);
                if (key < 0 || key >= 2000000000L) throw new AssertionError("Large key out of bounds");
            }
        }
        System.out.println("All permutation checks passed.");
        access();
        System.out.println("All access checks passed.");
    }

    /** Workers that share words of the bitmap must neither lose nor repeat a record. */
    private static void access() throws Exception {
        for (int n : new int[]{1, 63, 64, 65, 1000003}) {
            Access access = new Access(null, n);
            BitSet expected = new BitSet(n);
            Thread[] workers = new Thread[8];
            for (int w = 0; w < workers.length; w++) {
                workers[w] = new Thread(() -> {
                    BitSet own = new BitSet(n);
                    for (int i = 0; i < 300000; i++) {
                        int key = ThreadLocalRandom.current().nextInt(n);
                        access.mark(key);
                        own.set(key);
                    }
                    synchronized (expected) { expected.or(own); }
                });
                workers[w].start();
            }
            for (Thread worker : workers) worker.join();
            access.mark(-1);
            access.mark(n);
            if (access.drain() != expected.cardinality()) throw new AssertionError("Wrong distinct count");
            if (access.drain() != 0) throw new AssertionError("A new phase must start at zero");
        }
    }
}
