import dbmetron.Coverage;
import java.util.BitSet;

/** Exhaustively check representative domains, including boundaries around powers of two. */
public final class CoverageTest {
    public static void main(String[] args) {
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
    }
}
