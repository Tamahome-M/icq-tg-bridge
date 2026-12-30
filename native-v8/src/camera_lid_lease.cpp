#include "camera_lid_lease.h"
#include <cerrno>
#include <cstring>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

namespace tmm {
bool CameraLidLease::request(const char *endpoint) {
    release();
    sockaddr_un address;
    if (!endpoint || std::strlen(endpoint) >= sizeof(address.sun_path))
        return false;
    std::memset(&address, 0, sizeof(address));
    address.sun_family = AF_UNIX;
    std::strcpy(address.sun_path, endpoint);
    fd_ = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd_ < 0)
        return false;
    // A full Unix socket backlog gives EAGAIN. Start the camera normally
    // in that case, just as when the optional watcher is absent.
    struct ucred peer;
    socklen_t length = sizeof(peer);
    if (fcntl(fd_, F_SETFD, FD_CLOEXEC) < 0 || fcntl(fd_, F_SETFL, O_NONBLOCK) < 0 ||
        connect(fd_, reinterpret_cast<sockaddr *>(&address), sizeof(address)) < 0 ||
        getsockopt(fd_, SOL_SOCKET, SO_PEERCRED, &peer, &length) < 0 ||
        length != sizeof(peer) || peer.uid != 0) {
        release();
        return false;
    }
    return true;
}
bool CameraLidLease::waiting() {
    char reply;
    const ssize_t received = recv(fd_, &reply, 1, 0);
    if (received < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR))
        return true;
    if (received != 1 || reply != '1')
        release();
    return false;
}
void CameraLidLease::release() {
    if (fd_ >= 0) {
        close(fd_);
        fd_ = -1;
    }
}
}
