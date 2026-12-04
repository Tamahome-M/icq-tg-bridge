package jimm;

import java.lang.reflect.Field;
import java.util.Arrays;
import java.util.Vector;

/** Inspect accepted UI events without executing packet/session side effects in a test. */
public final class UiQueueProbe {
    private static Field field(String name) {
        try {
            Field found = MainThread.class.getDeclaredField(name);
            found.setAccessible(true);
            return found;
        } catch (NoSuchFieldException failure) {
            throw new AssertionError(failure);
        }
    }

    private static final Field HEAD = field("queueHead");
    private static final Field COUNT = field("queuedEvents");
    private static final Field BYTES = field("queuedBytes");
    private static final Field REFRESH = field("pendingRefreshes");
    private static final Field SCHEDULED = field("queueScheduled");
    private static final Field RETRY_AT = field("scheduleRetryAt");
    private static final Object[][] data;
    static {
        try {
            data = (Object[][]) field("taskData").get(null);
        } catch (IllegalAccessException failure) {
            throw new AssertionError(failure);
        }
    }

    public static int size() throws IllegalAccessException {
        synchronized (data) { return COUNT.getInt(null); }
    }

    public static Object[] first() throws IllegalAccessException {
        synchronized (data) {
            if (COUNT.getInt(null) == 0) throw new AssertionError("empty UI queue");
            return data[HEAD.getInt(null)];
        }
    }

    public static void checkReleased() throws IllegalAccessException {
        synchronized (data) {
            if (COUNT.getInt(null) != 0 || BYTES.getInt(null) != 0 || REFRESH.getInt(null) != 0)
                throw new AssertionError("queue still accounts for drained tasks");
            for (Object[] payload : data)
                if (payload != null) throw new AssertionError("queue retained drained payload");
        }
    }

    public static void discard() throws IllegalAccessException {
        synchronized (data) {
            Arrays.fill(data, null);
            COUNT.setInt(null, 0);
            BYTES.setInt(null, 0);
            REFRESH.setInt(null, 0);
        }
    }

    public static void reset(Vector callbacks) throws IllegalAccessException {
        synchronized (data) {
            discard();
            SCHEDULED.setBoolean(null, false);
            RETRY_AT.setLong(null, 0);
            callbacks.removeAllElements();
        }
    }
}
