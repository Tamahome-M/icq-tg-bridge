// Run with the V8 firmware and a private /tmp (UID 0 exercises the watcher).
#include <qapplication.h>
#include <qdialog.h>
#include <qtimer.h>
#define private public
#include "capture.h"
#undef private
#include <cassert>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <dlfcn.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

static int peer = -1, opens = 0;
static bool interceptCreate = false, expectHeld = false;
class ForegroundObserver : public QObject {
    Q_OBJECT
  public:
    ForegroundObserver() : resumed(false) {}
    bool resumed;
  public slots:
    void resume() { resumed = true; }
};
static void checkPeer(bool held) {
    char c;
    ssize_t count = recv(peer, &c, 1, MSG_DONTWAIT);
    assert(held ? count < 0 && errno == EAGAIN : count == 0);
}
// Observe the point at which the application hands control to the camera.
// The firmware ABI and all its exports were resolved in the public entry point.
static QDialog *failCreate(int, int, QWidget *, const char *, bool, bool, const char *) {
    ++opens;
    checkPeer(expectHeld);
    return 0;
}
extern "C" void *__real_dlsym(void *, const char *);
extern "C" void *__wrap_dlsym(void *lib, const char *name) {
    if (interceptCreate && !strcmp(name, "CreateCameraDlg")) {
        QDialog *(*create)(int,int,QWidget *,const char *,bool,bool,const char *) = failCreate;
        void *result;
        memcpy(&result, &create, sizeof(result));
        return result;
    }
    return __real_dlsym(lib, name);
}
int main(int argc, char **argv) {
    QApplication app(argc, argv, false);
    const char *path = "/tmp/yam-camera-lid.sock";
    const char *video = "/tmp/test-camera-lid.3gp";
    tmm::CameraLidLease lease;
    assert(access(path, F_OK) < 0 && errno == ENOENT && !lease.request(path));
    int listener = socket(AF_UNIX, SOCK_STREAM, 0);
    sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strcpy(addr.sun_path, path);
    assert(listener >= 0 && bind(listener, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) == 0);
    assert(listen(listener, 2) == 0);
    if (getuid()) {
        assert(!lease.request(path));
        peer = accept(listener, 0, 0);
        checkPeer(false);
        close(peer);
    } else {
        for (int scenario = 0; scenario < 5; ++scenario) {
            tmm::CaptureController *client = new tmm::CaptureController;
            ForegroundObserver foreground;
            assert(QObject::connect(client, SIGNAL(videoDialogClosed()), &foreground, SLOT(resume())));
            client->recordVideo(video, 30, true, true);
            assert(client->busy() && client->waitingForLease_ && !client->dialog_ && !opens);
            peer = accept(listener, 0, 0);
            assert(peer >= 0 && (fcntl(client->lidLease_.fd_, F_GETFD) & FD_CLOEXEC));
            assert(client->setCoverClosed(true) && client->pendingClosed_);
            assert(client->setCoverClosed(false) && !client->pendingClosed_);
            checkPeer(true);
            if (scenario < 3) {
                expectHeld = scenario == 0;
                if (scenario < 2)
                    assert(write(peer, expectHeld ? "1" : "0", 1) == 1);
                else
                    client->leaseStart_ = QTime::currentTime().addSecs(-4);
                interceptCreate = true;
                QTime bound;
                bound.start();
                while (client->busy() && bound.elapsed() < 1500) {
                    app.processEvents();
                    usleep(2000);
                }
                interceptCreate = false;
                assert(opens == 1 && !client->busy() && !client->waitingForLease_);
                opens = 0;
            } else if (scenario == 3) {
                client->cancel();
                assert(!client->busy() && !client->waitingForLease_);
            }
            delete client;
            assert(foreground.resumed == (scenario < 3));
            checkPeer(false);
            assert(access(video, F_OK) < 0 && errno == ENOENT);
            close(peer);
        }
    }
    close(listener);
    assert(unlink(path) == 0);
    puts(getuid() ? "CAMERA LEASE PASS: untrusted peer" :
         "CAMERA LEASE PASS: absent, ack, rejection, timeout, cancel, destroy and lid transitions");
}
#include "camera_lid_test.moc"
