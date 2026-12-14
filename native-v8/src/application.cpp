#include "application.h"
#include "window.h"
namespace tmm {
int Application::slotReturnToIdle(int reason) {
    // On SAedition, flipStatusChanged(CLOSE) is immediately followed by
    // askReturnToIdle(-5001). The default slot would dismiss the dialog.
    if (reason == -5001 && mainWidget() && static_cast<Window *>(mainWidget())->cameraOnCover())
        return 0;
    return ZApplication::slotReturnToIdle(reason);
}
void Application::slotQuickQuit() {
    if (mainWidget()) {
        static_cast<Window *>(mainWidget())->suspend();
        mainWidget()->hide();
    }
}
void Application::slotRaise() {
    if (mainWidget())
        static_cast<Window *>(mainWidget())->resume();
}
int Application::slotUsbStorageInOut(bool connected) {
    if (connected)
        quit();
    return 0;
}
void Application::slotShutdown() {
    if (mainWidget())
        static_cast<Window *>(mainWidget())->saveState();
    ZApplication::slotShutdown();
}
int Application::slotKillactionByMassstorage() {
    quit();
    return 0;
}
} // namespace tmm
