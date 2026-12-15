#ifndef TMM_NATIVE_CAMERA_LID_LEASE_H
#define TMM_NATIVE_CAMERA_LID_LEASE_H

namespace tmm {
// The V8 Phone Settings lid watcher releases its own CPU vote while this
// connection is open. Older versions have no socket.
class CameraLidLease {
  public:
    CameraLidLease() : fd_(-1) {}
    ~CameraLidLease() { release(); }
    bool request(const char *endpoint = "/tmp/yam-camera-lid.sock");
    bool waiting();
    bool held() const { return fd_ >= 0; }
    void release();

  private:
    CameraLidLease(const CameraLidLease &);
    CameraLidLease &operator=(const CameraLidLease &);
    int fd_;
};
}
#endif
