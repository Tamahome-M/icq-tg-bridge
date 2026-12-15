// Deterministic tests of the Motorola ioctl sequence, independent of networking.
#include "keepalive_timer.h"
#include <assert.h>
#include <errno.h>
#include <poll.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

static uint64_t now = 1000;
static unsigned strict, fuzzy, deleted, done, lastPeriod;
static bool refuseFuzzy, failDone, backlog;
static int writer = -1;
namespace tmm {
uint64_t uptimeMs() { return now; }
uint64_t wallMs() { return now + 30000; }
} // namespace tmm

extern "C" int __wrap_open(const char *name, int, ...) {
    assert(!strcmp(name, "/dev/rtc_sw"));
    int fds[2];
    if (writer >= 0)
        close(writer);
    assert(pipe(fds) == 0);
    writer = fds[1];
    return fds[0];
}

extern "C" int __wrap_ioctl(int fd, unsigned long action, ...) {
    if (action == _IO('q', 4)) {
        ++done;
        if (backlog) {
            // A second job arrived while the first write was blocked.
            char byte;
            pollfd p = {fd, POLLIN, 0};
            if (poll(&p, 1, 0) > 0) {
                assert(read(fd, &byte, 1) == 1);
                backlog = false;
            } else
                assert(write(writer, "+", 1) == 1);
        }
        errno = EIO;
        return failDone ? -1 : 0;
    }
    va_list args;
    va_start(args, action);
    const unsigned *t = static_cast<const unsigned *>(va_arg(args, void *));
    va_end(args);
    unsigned seconds = t[0] * 3600 + t[1] * 60 + t[2];
    assert(t[3] == 0);
    if (action == _IOW('q', 3, unsigned *)) {
        assert(lastPeriod == seconds);
        ++deleted;
    } else if (action == _IOW('q', 2, unsigned *)) {
        assert(seconds == 120);
        ++fuzzy;
        if (refuseFuzzy) {
            errno = ENOTTY;
            return -1;
        }
        lastPeriod = seconds;
    } else {
        assert(action == _IOW('q', 1, unsigned *));
        ++strict;
        lastPeriod = seconds;
    }
    return 0;
}

static void start(tmm::KeepaliveTimer &timer, unsigned seconds = 120) {
    timer.reset(seconds);
    assert(timer.due());
    timer.sent();
    assert(!timer.due() && timer.timeoutMs() == int(seconds * 1000));
}
static bool tick(tmm::KeepaliveTimer &timer, unsigned ms) {
    now += ms;
    timer.observed(POLLIN);
    return timer.due();
}

int main() {
    tmm::KeepaliveTimer timer;
    start(timer);
    now += 200;
    timer.received();
    timer.received();
    assert(strict == 1 && fuzzy == 1 && deleted == 1);
    assert(!tick(timer, 34800));
    assert(done == 1 && timer.timeoutMs() == 145000);
    now += 85000;
    assert(!timer.due()); // Suppress the old independent 120 s wakeup.
    assert(tick(timer, 35000));
    timer.sent();
    for (int i = 0; i < 30; ++i) {
        timer.received();
        assert(tick(timer, 120000));
        timer.sent();
    }
    assert(done == 32 && fuzzy == 1 && strict == 1 && deleted == 1);
    // An unanswered ping gets a full interval even after a delayed send.
    assert(!tick(timer, 90000));
    assert(timer.timeoutMs() == 30000);
    now += 30000;
    assert(timer.due());
    timer.sent();
    assert(strict == 2 && deleted == 2 && !timer.due());

    // Silent, slow or custom peers retain the original deadlines.
    start(timer);
    now += 120000;
    assert(timer.due());
    timer.sent();
    timer.received();
    start(timer);
    now += 6000;
    timer.received();
    assert(timer.timeoutMs() == 114000);
    start(timer, 110);
    timer.received();
    assert(timer.timeoutMs() == 110000 && fuzzy == 1);

    refuseFuzzy = true;
    start(timer);
    unsigned before = strict;
    timer.received();
    assert(fuzzy == 2 && strict == before + 1 && timer.fd() >= 0 && timer.timeoutMs() == 120000);
    refuseFuzzy = false;
    start(timer);
    timer.received();
    assert(!tick(timer, 0));
    assert(tick(timer, 0)); // Both clocks frozen, but a full hardware period elapsed.
    backlog = true;
    timer.sent();
    assert(!backlog && !timer.due() && timer.timeoutMs() == 120000);

    start(timer);
    timer.received();
    assert(!tick(timer, 1000));
    now += 179000;
    assert(timer.due()); // Lost hardware tick, bounded software fallback.
    timer.sent();
    assert(!timer.due() && timer.timeoutMs() == 120000);

    start(timer);
    timer.received();
    failDone = true;
    assert(!tick(timer, 1000) && timer.fd() < 0 && timer.timeoutMs() == 119000);
    failDone = false;
    start(timer);
    timer.received();
    timer.observed(POLLIN);
    before = done;
    timer.reset(0);
    assert(done == before + 1 && timer.fd() < 0 && !timer.due() && timer.timeoutMs() == -1);
    close(writer);
    puts("PASS Motorola RTC alignment, reply deadlines, backlog, fallback, reset");
}
