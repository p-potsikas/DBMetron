package dbmetron;

import java.util.Map;
import java.util.Properties;
import java.util.Set;
import java.util.Vector;
import java.util.HashMap;
import site.ycsb.ByteIterator;
import site.ycsb.DB;
import site.ycsb.Status;
import site.ycsb.workloads.CoreWorkload;

/**
 * YCSB can retry a failed insert, but the first attempt consumes the field values. The retry would
 * then store the record with empty fields. Rewind the values so every attempt writes full fields.
 */
public final class Load extends CoreWorkload {
    private final ThreadLocal<Rewind> clients = new ThreadLocal<>();

    @Override public boolean doInsert(DB db, Object state) {
        Rewind client = clients.get();
        if (client == null || client.db != db) clients.set(client = new Rewind(db));
        return super.doInsert(client, state);
    }

    private static final class Rewind extends DB {
        private final DB db;

        Rewind(DB db) { this.db = db; }

        @Override public Status insert(String table, String key, Map<String, ByteIterator> values) {
            for (ByteIterator value : values.values()) value.reset();
            return db.insert(table, key, values);
        }

        // CoreWorkload.doInsert only inserts. The rest of the contract is delegated unchanged.
        @Override public Status read(String table, String key, Set<String> fields,
                Map<String, ByteIterator> result) {
            return db.read(table, key, fields, result);
        }

        @Override public Status scan(String table, String start, int count, Set<String> fields,
                Vector<HashMap<String, ByteIterator>> result) {
            return db.scan(table, start, count, fields, result);
        }

        @Override public Status update(String table, String key, Map<String, ByteIterator> values) {
            return db.update(table, key, values);
        }

        @Override public Status delete(String table, String key) { return db.delete(table, key); }

        @Override public Properties getProperties() { return db.getProperties(); }
    }
}
