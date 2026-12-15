#ifndef TMM_KEEPALIVE_TIMER_H
#define TMM_KEEPALIVE_TIMER_H

#include <stdint.h>

namespace tmm {
// The Motorola driver associates jobs with the calling thread, including poll
// and close. Only the BOS worker may operate an active timer.
class KeepaliveTimer {
    int fd_;
    unsigned seconds_, count_;
    enum Mode { Strict, Aligning, Aligned } mode_;
    bool armed_, pending_, answered_;
    uint64_t lastUptime_, lastWall_;

    void closeDevice();
    void deviceError(const char *operation);
    void setTimer(bool align);
    void finishTick();
    uint64_t ageMs() const;
    uint64_t deadlineMs() const;

  public:
    KeepaliveTimer();
    ~KeepaliveTimer();
    void reset(unsigned seconds);
    int fd() const {
        return fd_;
    }
    short pollNow() const;
    int timeoutMs() const;
    void observed(short events);
    void received();
    bool due();
    void sent();

  private:
    KeepaliveTimer(const KeepaliveTimer &);
    KeepaliveTimer &operator=(const KeepaliveTimer &);
};
} // namespace tmm
#endif
