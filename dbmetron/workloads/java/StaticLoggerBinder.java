package org.slf4j.impl;

import java.lang.reflect.Proxy;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import org.slf4j.ILoggerFactory;
import org.slf4j.Logger;
import org.slf4j.helpers.NOPLogger;
import org.slf4j.spi.LoggerFactoryBinder;

/** Capture exceptions swallowed by the YCSB binding without printing keys or values. */
public final class StaticLoggerBinder implements LoggerFactoryBinder {
    public static String REQUESTED_API_VERSION = "1.7.25";
    private static final StaticLoggerBinder INSTANCE = new StaticLoggerBinder();
    private static final AtomicInteger errors = new AtomicInteger();

    public static StaticLoggerBinder getSingleton() { return INSTANCE; }

    private static void describe(StringBuilder text, Throwable cause, int depth) {
        if (cause == null || depth >= 5) return;
        text.append(" ").append(cause.getClass().getName());
        for (String prop : new String[]{"ConsistencyLevel", "ReceivedAcknowledgements",
                "RequiredAcknowledgements", "WriteType", "AliveReplicas", "RequiredReplicas"}) {
            try {
                Object value = cause.getClass().getMethod("get" + prop).invoke(cause);
                if (value instanceof Number || value instanceof Enum<?>)
                    text.append(" ").append(prop).append("=").append(value);
            } catch (ReflectiveOperationException ignored) { }
        }
        try {
            Object children = cause.getClass().getMethod("getErrors").invoke(cause);
            if (children instanceof Map<?, ?>) {
                int n = 0;
                for (Object child : ((Map<?, ?>) children).values()) {
                    if (child instanceof Throwable) describe(text, (Throwable) child, depth + 1);
                    if (++n >= 2) break;
                }
            }
        } catch (ReflectiveOperationException ignored) { }
        describe(text, cause.getCause(), depth + 1);
    }

    private static void record(Object arg) {
        if (arg instanceof Object[]) {
            for (Object value : (Object[]) arg) record(value);
        } else if (arg instanceof Throwable && errors.incrementAndGet() <= 32) {
            StringBuilder text = new StringBuilder("DBMETRON_DRIVER");
            describe(text, (Throwable) arg, 0);
            System.err.println(text);
        }
    }

    private final Logger binding = (Logger) Proxy.newProxyInstance(
        Logger.class.getClassLoader(), new Class<?>[]{Logger.class}, (proxy, method, args) -> {
            if (method.getName().equals("error")) record(args);
            if (method.getName().equals("isErrorEnabled")) return true;
            return method.invoke(NOPLogger.NOP_LOGGER, args);
        });
    private final ILoggerFactory factory = name ->
        name.startsWith("site.ycsb.db.Cassandra") ? binding : NOPLogger.NOP_LOGGER;

    public ILoggerFactory getLoggerFactory() { return factory; }
    public String getLoggerFactoryClassStr() { return factory.getClass().getName(); }
}
