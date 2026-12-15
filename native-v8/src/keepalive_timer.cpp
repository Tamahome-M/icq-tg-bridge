#include "keepalive_timer.h"
#include "transport.h"
#include <sys/ioctl.h>
#include <limits.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

namespace tmm {
namespace {
// Motorola's linux/rtc.h uses a pointer, not the struct size, in the ioctl ABI.
struct StopwatchPeriod {
    unsigned hours, minutes, seconds, hundredths;
};
const unsigned long setPeriod = _IOW('q', 1, StopwatchPeriod *);
const unsigned long setFuzzyPeriod = _IOW('q', 2, StopwatchPeriod *);
const unsigned long deletePeriod = _IOW('q', 3, StopwatchPeriod *);
const unsigned long jobDone = _IO('q', 4);

int stopwatch(int fd, unsigned long action, void *argument = 0) {
    int result;
    do {
        result = ioctl(fd, action, argument);
    } while (result < 0 && errno == EINTR);
    return result;
}
bool elapsed(uint64_t now, uint64_t &start, uint64_t period) {
    if (!now)
        return false;
    if (!start || now < start)
        start = now;
    return now - start >= period;
}
} // namespace

KeepaliveTimer::KeepaliveTimer()
    : fd_(-1), seconds_(0), count_(0), mode_(Strict), armed_(false), pending_(false),
      answered_(false), lastUptime_(0), lastWall_(0) {}
KeepaliveTimer::~KeepaliveTimer() {
    closeDevice();
}
void KeepaliveTimer::closeDevice() {
    if (fd_ >= 0) {
        if (pending_)
            stopwatch(fd_, jobDone);
        ::close(fd_); // rtc_sw_release removes the worker's requests, including unclaimed ticks.
    }
    fd_ = -1;
    mode_ = Strict;
    armed_ = pending_ = false;
}
void KeepaliveTimer::deviceError(const char *operation) {
    fprintf(stderr, "OSCAR keepalive: %s: %s, using software timer\n", operation, strerror(errno));
    closeDevice();
}
void KeepaliveTimer::reset(unsigned seconds) {
    closeDevice();
    seconds_ = seconds;
    count_ = 0;
    answered_ = false;
    if (!seconds)
        return;
    fd_ = open("/dev/rtc_sw", O_RDWR | O_NONBLOCK);
    if (fd_ < 0 || fcntl(fd_, F_SETFD, FD_CLOEXEC) < 0)
        deviceError("/dev/rtc_sw");
}
short KeepaliveTimer::pollNow() const {
    if (fd_ < 0)
        return 0;
    pollfd timer = {fd_, POLLIN, 0};
    return poll(&timer, 1, 0) > 0 ? timer.revents : 0;
}
void KeepaliveTimer::observed(short events) {
    // rtc_sw_poll itself claims one expiration. A read would wait for another.
    if (events & POLLIN)
        pending_ = true;
    if (events & (POLLERR | POLLHUP | POLLNVAL)) {
        errno = EIO;
        deviceError("poll(/dev/rtc_sw)");
    }
}
void KeepaliveTimer::finishTick() {
    if (!pending_)
        return;
    pending_ = false;
    if (stopwatch(fd_, jobDone) < 0)
        deviceError("RTC_SW_JOB_DONE");
}
void KeepaliveTimer::setTimer(bool align) {
    if (fd_ < 0)
        return;
    StopwatchPeriod period = {seconds_ / 3600, seconds_ / 60 % 60, seconds_ % 60, 0};
    if (armed_ && stopwatch(fd_, deletePeriod, &period) < 0) {
        deviceError("RTC_SW_DELTIME");
        return;
    }
    if (align && stopwatch(fd_, setFuzzyPeriod, &period) == 0) {
        armed_ = true;
        mode_ = Aligning;
        fprintf(stderr, "OSCAR keepalive: aligned rtc_sw enabled\n");
        return;
    }
    mode_ = Strict;
    if (stopwatch(fd_, setPeriod, &period) == 0)
        armed_ = true;
    else
        deviceError("RTC_SW_SETTIME");
}
void KeepaliveTimer::received() {
    if (!count_ || answered_)
        return;
    // Only shift the default cadence once, after the peer has responded.
    // Keep the original reply deadline for silent peers and custom settings.
    if (count_ == 1 && seconds_ == 120 && armed_ && !pending_ && ageMs() <= 5000)
        setTimer(true);
    answered_ = true;
}
uint64_t KeepaliveTimer::deadlineMs() const {
    uint64_t interval = uint64_t(seconds_) * 1000;
    if (mode_ == Strict || !answered_)
        return interval;
    // The first period may span one additional clock minute. Afterwards
    // give the hardware tick priority over the poll timeout at the boundary.
    return interval + (count_ == 1 ? 60000 : 1000);
}
bool KeepaliveTimer::due() {
    if (!seconds_)
        return false;
    if (!count_ || (pending_ && mode_ == Strict))
        return true;
    if (pending_) {
        // FUZZ first reports the phase (often the very next minute), not
        // necessarily a full interval. Keep the request for subsequent ticks.
        const bool first = mode_ == Aligning;
        mode_ = Aligned;
        const uint64_t age = ageMs();
        const uint64_t interval = uint64_t(seconds_) * 1000;
        // A normal tick can lead the write timestamp slightly. Do not use
        // this tolerance when testing an unanswered ping. If both software
        // clocks stopped during suspend, the RTC is the only time source.
        if (age >= interval || (!first && (age == 0 || (answered_ && age + 1000 >= interval))))
            return true;
        finishTick();
        // A clock adjustment or a late write can move a regular tick too
        // close to the last probe. Fall back to its original deadline.
        if (!first)
            mode_ = Strict;
    }
    const uint64_t period = deadlineMs();
    return elapsed(uptimeMs(), lastUptime_, period) || elapsed(wallMs(), lastWall_, period);
}
uint64_t KeepaliveTimer::ageMs() const {
    const uint64_t up = uptimeMs(), wall = wallMs();
    uint64_t age = lastUptime_ && up >= lastUptime_ ? up - lastUptime_ : 0;
    if (lastWall_ && wall >= lastWall_ && wall - lastWall_ > age)
        age = wall - lastWall_;
    return age;
}
int KeepaliveTimer::timeoutMs() const {
    if (!seconds_)
        return -1;
    if (!count_ || pending_)
        return 0;
    // Either clock can reach the deadline first after suspend. The RTC fd
    // remains in poll even when the software deadline looks far away.
    const uint64_t age = ageMs();
    const uint64_t interval = deadlineMs();
    if (age >= interval)
        return 0;
    return interval - age > INT_MAX ? INT_MAX : int(interval - age);
}
void KeepaliveTimer::sent() {
    const char *source = !count_ ? "initial" : pending_ ? "rtc_sw" : "software";
    lastUptime_ = uptimeMs();
    lastWall_ = wallMs();
    bool periodic = pending_ && mode_ == Aligned && answered_;
    ++count_;
    answered_ = false;
    finishTick();
    // Poll claims a single job. Drop any accumulated jobs by restarting
    // from this successful write instead of sending catch-up probes.
    if (periodic) {
        observed(pollNow());
        if (pending_) {
            finishTick();
            periodic = false;
        }
    }
    if (!periodic)
        setTimer(false);
    fprintf(stderr, "OSCAR keepalive #%u sent (%s, %u s, rtc_sw %s)\n", count_, source, seconds_,
            armed_ ? "on" : "off");
}
} // namespace tmm
