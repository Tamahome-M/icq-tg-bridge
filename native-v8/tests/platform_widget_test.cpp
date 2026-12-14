// Isolated QWS only. Executes native widget ABI; never opens a camera/player.
#include "zapplication_v8.h"
#include <ZKeyDef.h>
#include <qtimer.h>
#include <RES_ICON_Reader.h>
#include <qpixmap.h>
#include <qwidget.h>
#include <qdatastream.h>
#include <qbuffer.h>
#define private public
#include "external_display.h"
#undef private
#include <dlfcn.h>
#include <cassert>
#include <cstdlib>
#include <cstring>
#include <cstdio>
extern "C" void UTIL_SetPowerOnHandleStatus(int);
extern "C" void UTIL_SetFlipStatus(int);
extern "C" void UTIL_SetKeypadLockStatus(bool);
template <class T> T fn(void *p) {
    assert(p);
    T f;
    std::memcpy(&f, &p, sizeof(f));
    return f;
}
// Read back the last InfoData held by the real SAedition InfoClient.
static void checkCard(tmm::ExternalDisplay &display, const QString &expected) {
    QByteArray payload;
    QDataStream out(payload, IO_WriteOnly);
    void *info = reinterpret_cast<char *>(display.client_) + 52;
    fn<QDataStream &(*)(QDataStream &, const void *)>(
        dlsym(display.library_, "_ZN3CLIlsER11QDataStreamRKNS_8InfoDataE"))(out, info);
    QDataStream in(payload, IO_ReadOnly);
    QString title, text, left, right, image;
    Q_INT8 buttons;
    Q_INT32 id;
    in >> title >> text >> buttons >> id >> left >> right >> image;
    assert(title == "TeleMotoMax" && text == expected && !buttons && id == 18 && image == "im_icq_cli4");
    // SAedition openwindow builds the label under the icon from InfoData + 8.
    assert(*reinterpret_cast<const QString *>(static_cast<char *>(info) + 8) == expected);
}
static void checkNotification() {
    tmm::ExternalDisplay display;
    const QString first = QString::fromUtf8("Мария\n2 новых сообщения");
    const QString latest = QString::fromUtf8("Иван\nСемья\n4 новых сообщения");
    assert(display.showText("TeleMotoMax", "1", 10));
    assert(display.showText("TeleMotoMax", first, 10));
    display.sessionReady();
    checkCard(display, first);
    assert(!display.refresh_.isActive());
    assert(display.showText("TeleMotoMax", "3", 10));
    assert(display.showText("TeleMotoMax", latest, 10));
    assert(display.refresh_.isActive());
    checkCard(display, first);
    display.refresh_.stop();
    display.publish();
    checkCard(display, latest);
    assert(display.showText("TeleMotoMax", "5", 10));
    display.clear();
    assert(!display.client_ && !display.refresh_.isActive() && !display.lifetime_.isActive());
    assert(display.title_.isEmpty() && display.text_.isEmpty());
    fprintf(stderr, "OUTER PASS: native ICQ flower, latest count, session cleanup\n");
}
int main(int argc, char **argv) {
    if (!getenv("V8_QWS_LOCAL_ONLY"))
        return 3;
    ZApplication app(argc, argv, QApplication::GuiServer);
    UTIL_SetPowerOnHandleStatus(10);
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    UTIL_SetKeypadLockStatus(false);
    RES_ICON_Reader reader;
    // A missing resource returns a non-null 32x32 warning icon on SAedition.
    const QPixmap flower = reader.getIcon("im_icq_cli4", true);
    assert(flower.width() == 40 && flower.height() == 20);
    checkNotification();
    QWidget window;
    window.resize(240, 320);
    app.setMainWidget(&window);
    window.show();
    void *library = dlopen("libezx_mp_utility.so.1", RTLD_NOW | RTLD_GLOBAL);
    assert(library);
    unsigned long *block = static_cast<unsigned long *>(std::calloc(1, 256));
    assert(block);
    block[0] = 0x12345678;
    block[63] = 0x87654321;
    void *widget = block + 1;
    fn<void (*)(void *, QWidget *, const char *, unsigned)>(dlsym(
        library, "_ZN14MP_VideoWidgetC1EP7QWidgetPKcj"))(widget, &window, "tmm-video-test", 0);
    assert(block[0] == 0x12345678 && block[63] == 0x87654321);
    QWidget *w = static_cast<QWidget *>(widget);
    w->setGeometry(0, 40, 240, 180);
    w->show();
    // Ezx_VideoDevice has a secondary vtable at native QWidget base +196.
    void **interface = 0;
    std::memcpy(&interface, static_cast<char *>(widget) + 196, 4);
    assert(interface);
    assert(fn<int (*)(void *)>(dlsym(library, "_ZThn196_N14MP_VideoWidget8getWidthEv"))(
               static_cast<char *>(widget) + 196) == 240);
    assert(fn<int (*)(void *)>(dlsym(library, "_ZThn196_N14MP_VideoWidget9getHeightEv"))(
               static_cast<char *>(widget) + 196) == 180);
    QTimer::singleShot(1000, &app, SLOT(quit()));
    int result = app.QApplication::exec();
    fn<void (*)(void *)>(dlsym(library, "_ZN14MP_VideoWidgetD1Ev"))(widget);
    assert(block[0] == 0x12345678 && block[63] == 0x87654321);
    std::free(block);
    std::puts("native MP_VideoWidget: 248-byte constructor/destructor guards, interface+196, "
              "geometry PASS");
    return result;
}
