package jimm.comm;

import java.lang.reflect.Field;
import java.util.TimerTask;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;
import jimm.Jimm;
import jimm.JimmException;
import jimm.Options;
import jimm.SplashCanvas;
import jimm.Threads;
import jimm.TimerTasks;
import jimm.comm.connections.Connection;

/** Runs the real ICQ worker and keepalive timer against a controllable transport. */
public final class ClientPingTest {
    private static final long INTERVAL = Options.keepAliveMillis();
    private static final long WAIT_MS = 3000;

    static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }

    static Field field(String name) throws Exception {
        Field f = Icq.class.getDeclaredField(name);
        f.setAccessible(true);
        return f;
    }

    static void until(BooleanSupplier condition, String message) throws Exception {
        long end = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(WAIT_MS);
        while (!condition.getAsBoolean() && System.nanoTime() < end) Thread.sleep(2);
        check(condition.getAsBoolean(), message);
    }

    static void await(CountDownLatch latch, String message) {
        try { check(latch.await(WAIT_MS, TimeUnit.MILLISECONDS), message); }
        catch (InterruptedException e) { throw new AssertionError(e); }
    }

    // The harness substitutes this socket for the one created by Icq.run().
    public static class Socket extends Connection {
        final CountDownLatch entered = new CountDownLatch(1);
        final CountDownLatch closing = new CountDownLatch(1);
        final CountDownLatch closeFinished = new CountDownLatch(1);
        final CountDownLatch reading = new CountDownLatch(1);
        final CountDownLatch wrote = new CountDownLatch(1);
        volatile CountDownLatch releaseWrite, releaseClose, releaseRead, finishSend;
        volatile int pings, closes;
        volatile boolean fail, oom;
        volatile Thread writer;

        public void sendPacket(Packet packet) throws JimmException {
            byte[] bytes = packet.toByteArray();
            check(bytes.length == 6 && bytes[1] == 5, "expected one FLAP keepalive");
            writer = Thread.currentThread();
            writeStartedAt = System.currentTimeMillis();
            try {
                pings++;
                entered.countDown();
                if (releaseWrite != null) await(releaseWrite, "write stayed blocked");
                if (fail) throw new JimmException(120, 3, JimmException.ICQ_MAIN);
                if (oom) throw new OutOfMemoryError("serializing a ping");
            } finally {
                writeStartedAt = 0;
            }
            wrote.countDown();
            if (finishSend != null) await(finishSend, "post-write callback stayed blocked");
        }

        public void forceDisconnect() {
            closes++;
            closing.countDown();
            try {
                if (releaseClose != null) await(releaseClose, "close stayed blocked");
            } finally { closeFinished.countDown(); }
        }

        public Packet getPacket() throws JimmException {
            reading.countDown();
            if (releaseRead != null) await(releaseRead, "read stayed blocked");
            return super.getPacket();
        }

        void startOtherWrite() { writeStartedAt = System.currentTimeMillis(); }

        void receive() {
            queuePacket(new byte[]{42, 5, 0, 0, 0, 0});
            synchronized (Icq.getWaitObj()) { Icq.getWaitObj().notifyAll(); }
        }
    }

    static final class Session implements AutoCloseable {
        final Thread owner = new Thread(new Icq(), "ICQ test connection");
        final Socket socket;
        final TimerTasks timer;

        Session(int limit) throws Exception {
            Options.limit = limit;
            Options.keepalive = true;
            Threads.retries = 0;
            SplashCanvas.error = null;
            Icq.setDisconnected(false);
            Icq.reconnect_attempts = 3;
            synchronized (Icq.class) { field("thread").set(null, owner); }
            owner.start();
            Field task = field("keepAliveTimerTask");
            long end = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(WAIT_MS);
            while (true) {
                synchronized (Icq.class) {
                    if (task.get(null) != null) {
                        timer = (TimerTasks)task.get(null);
                        socket = (Socket)field("c").get(null);
                        field("connected").setBoolean(null, true);
                        break;
                    }
                }
                check(System.nanoTime() < end, "ICQ worker failed to install its timer");
                Thread.sleep(2);
            }
        }

        int unanswered() { return Icq.getUnansweredPings(owner, socket); }

        long lastSent() throws Exception {
            synchronized (Icq.getWaitObj()) { return field("lastPingAt").getLong(null); }
        }

        void tick(long now) { Icq.keepAliveTick(owner, socket, now); }

        void send(int total, int missing) throws Exception {
            tick(Math.max(System.currentTimeMillis(), lastSent() + INTERVAL));
            until(() -> socket.pings == total && unanswered() == missing, "ping " + total + " not recorded");
            check(socket.writer == owner, "GPRS write ran outside the ICQ loop");
        }

        void waitClosed() throws Exception {
            await(socket.closing, "watchdog never closed the socket");
            owner.join(WAIT_MS);
            check(!owner.isAlive() && !Icq.isConnected() && timer.isCanceled(), "worker/timer survived failure");
            until(() -> Threads.retries == 1, "reconnect was not requested");
            check(socket.closes == 1 && SplashCanvas.error != null && SplashCanvas.error.startsWith("#120."),
                    "expected one close and a network error for the failed session");
        }

        public void close() throws Exception {
            if (socket.finishSend != null) socket.finishSend.countDown();
            if (socket.releaseRead != null) socket.releaseRead.countDown();
            if (socket.releaseClose != null) socket.releaseClose.countDown();
            if (socket.releaseWrite != null) socket.releaseWrite.countDown();
            if (Icq.isCurrentConnection(owner, socket)) Icq.disconnect(true);
            owner.join(WAIT_MS);
            check(!owner.isAlive(), "ICQ worker survived teardown");
        }
    }

    static void threshold(int limit) throws Exception {
        try (Session s = new Session(limit)) {
            check(s.unanswered() == 0, "inherited misses");
            for (int sent = 1; sent <= limit; sent++) s.send(sent, sent);
            s.tick(s.lastSent() + INTERVAL - 1);
            check(s.socket.pings == limit && Threads.retries == 0, "last ping lost its reply interval");
            s.tick(s.lastSent() + INTERVAL);
            s.waitClosed();
            s.timer.run();
            check(s.socket.pings == limit && Threads.retries == 1, "cancelled timer fired twice");
        }
    }

    static void timerMarker() {
        final CountDownLatch ran = new CountDownLatch(1);
        Jimm.getTimerRef().schedule(new TimerTask() { public void run() { ran.countDown(); } }, 0);
        await(ran, "blocked socket stalled the shared timer");
    }

    static void blockedWrite() throws Exception {
        try (Session s = new Session(3)) {
            s.socket.releaseWrite = new CountDownLatch(1);
            s.socket.releaseClose = new CountDownLatch(1);
            long beforeSend = System.currentTimeMillis();
            Jimm.getTimerRef().schedule(new TimerTask() { public void run() { s.timer.run(); } }, 0);
            await(s.socket.entered, "timer failed to wake the ICQ worker");
            timerMarker();
            long start = s.socket.getWriteStartedAt();
            for (int i = 0; i < 6; i++) s.tick(start + INTERVAL);
            s.socket.receive();
            s.tick(beforeSend + 3 * INTERVAL - 1);
            check(s.socket.pings == 1 && s.unanswered() == 0 && s.socket.closes == 0,
                    "in-flight write counted as unanswered or closed early");
            s.tick(start + 3 * INTERVAL);
            await(s.socket.closing, "input traffic masked a stalled write");
            timerMarker();
            s.socket.releaseClose.countDown();
            s.socket.releaseWrite.countDown();
            s.waitClosed();
        }
    }

    static void slowCallbackAfterFlush() throws Exception {
        try (Session s = new Session(1)) {
            s.socket.finishSend = new CountDownLatch(1);
            s.timer.run();
            await(s.socket.wrote, "ping never flushed");
            check(s.socket.getWriteStartedAt() == 0, "transport still reports a write");
            long now = System.currentTimeMillis();
            for (int i = 1; i <= 4; i++) s.tick(now + i * INTERVAL);
            s.socket.finishSend.countDown();
            until(() -> s.unanswered() == 1, "slow post-flush callback prevented ping completion");
            check(s.socket.closes == 0 && s.socket.pings == 1 && Threads.retries == 0,
                    "slow callback caused a socket timeout or duplicate pings");
        }
    }

    static void stalledOtherWrite() throws Exception {
        try (Session s = new Session(2)) {
            s.socket.startOtherWrite();
            long start = s.socket.getWriteStartedAt();
            s.socket.receive();
            s.tick(start + 2 * INTERVAL);
            s.waitClosed();
            check(s.socket.pings == 0, "stalled application write was mistaken for unanswered pings");
        }
    }

    static void queuedPing() throws Exception {
        try (Session s = new Session(2)) {
            final CountDownLatch busy = new CountDownLatch(1), finish = new CountDownLatch(1);
            Icq.requestAction(new Action(false, true) {
                protected void init() { busy.countDown(); await(finish, "action stayed blocked"); }
                protected boolean forward(Packet p) { return false; }
                public boolean isCompleted() { return finish.getCount() == 0; }
                public boolean isError() { return false; }
            });
            await(busy, "test action did not start");
            try {
                long now = System.currentTimeMillis();
                for (int i = 0; i < 8; i++) s.tick(now + i * INTERVAL);
                check(s.socket.pings == 0 && s.unanswered() == 0 && Threads.retries == 0,
                        "queued pings exhausted the budget before transport dispatch");
            } finally { finish.countDown(); }
            until(() -> s.unanswered() == 1, "pending ping never dispatched");
            check(s.socket.pings == 1, "missed timer runs caused a ping burst");
        }
    }

    static void repliesAndSettings() throws Exception {
        try (Session s = new Session(1)) {
            Options.keepalive = false;
            s.timer.run();
            check(s.socket.pings == 0 && s.unanswered() == 0, "disabled timer posted a ping");
            Options.keepalive = true;
            s.socket.releaseRead = new CountDownLatch(1);
            s.socket.releaseWrite = new CountDownLatch(1);
            s.timer.run();
            await(s.socket.entered, "ping not dispatched");
            s.socket.receive();  // Reader queued a reply before flush returned or the ICQ worker could process it.
            s.socket.releaseWrite.countDown();
            await(s.socket.reading, "reply never reached the ICQ loop");
            check(s.unanswered() == 0 && s.lastSent() > 0, "early reply became an unanswered ping");
            s.socket.releaseRead.countDown();
            until(() -> s.socket.available() == 0, "reply never left the receive queue");
            s.send(2, 1);
            Options.limit = 3;
            s.send(3, 2);
            s.socket.receive();
            until(() -> s.unanswered() == 0, "ordinary bridge traffic did not reset misses");
            s.send(4, 1);
            Options.limit = 1;
            s.tick(s.lastSent() + INTERVAL);
            s.waitClosed();
        }
    }

    static void oldSession(boolean fail) throws Exception {
        try (Session old = new Session(1)) {
            old.socket.fail = fail;
            old.socket.releaseWrite = new CountDownLatch(1);
            old.timer.run();
            await(old.socket.entered, "old connection never started its write");
            Icq.disconnect(true);
            try (Session next = new Session(1)) {
                old.timer.run();
                old.socket.releaseWrite.countDown();
                old.owner.join(WAIT_MS);
                check(!old.owner.isAlive() && next.lastSent() == 0 && next.unanswered() == 0
                        && next.socket.pings == 0 && Icq.isConnected() && Threads.retries == 0,
                        "old write completion/timer affected replacement session");
                next.send(1, 1);
            }
        }
    }

    static void replacingWhileClosing() throws Exception {
        try (Session old = new Session(1)) {
            old.socket.releaseClose = new CountDownLatch(1);
            old.send(1, 1);
            old.tick(old.lastSent() + INTERVAL);
            await(old.socket.closing, "failed session never began closing");
            check(Threads.retries == 1, "stalled close delayed reconnect");
            try (Session next = new Session(3)) {
                next.send(1, 1);
                check(old.socket.closeFinished.getCount() == 1, "new session waited for old socket cleanup");
                old.socket.releaseClose.countDown();
                await(old.socket.closeFinished, "old socket did not finish cleanup");
                old.owner.join(WAIT_MS);
                next.send(2, 2);
                check(!old.owner.isAlive() && Threads.retries == 0 && old.socket.closes == 1,
                        "stale close affected replacement session");
            }
        }
    }

    static void outOfMemory() throws Exception {
        try (Session s = new Session(2)) {
            s.socket.oom = true;
            s.timer.run();
            s.waitClosed();
            timerMarker();
        }
    }

    public static void main(String[] args) throws Exception {
        try {
            for (int limit = 1; limit <= 10; limit++) threshold(limit);
            queuedPing();
            blockedWrite();
            stalledOtherWrite();
            slowCallbackAfterFlush();
            repliesAndSettings();
            oldSession(false);
            oldSession(true);
            replacingWhileClosing();
            outOfMemory();
            System.out.println("PASS: real ICQ worker, full reply intervals, live settings, queued and blocked writes, shared timer, early replies, stale sessions and ping OOM");
        } finally { Jimm.jimm.cancelTimer(); }
    }
}
