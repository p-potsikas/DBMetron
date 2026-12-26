package javax.xml.bind;

/** Only the two Base64 calls used by YCSB 0.17's HDR log codec on Java 17. */
public final class DatatypeConverter {
    private DatatypeConverter() {}
    public static String printBase64Binary(byte[] data) {
        return java.util.Base64.getEncoder().encodeToString(data);
    }
    public static byte[] parseBase64Binary(String text) {
        return java.util.Base64.getDecoder().decode(text);
    }
}
