// SAedition ARM/QWS only. Use the firmware's actual camera model, rotation,
// encoder and 3GP muxer. Replace the hardware controller and sensor frames.
#include "zapplication_v8.h"
#include "camera_video_fixture.h"
#include <qdialog.h>
#include <qpixmap.h>
#include <new>
#include <qdatetime.h>
#include <qguardedptr.h>
#define private public
#include "camera_ui_v8.h"
#undef private
#include <ZKeyDef.h>
#include <assert.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
extern "C" void UTIL_SetPowerOnHandleStatus(int);
extern "C" void UTIL_SetFlipStatus(int);
extern "C" void UTIL_SetKeypadLockStatus(bool);

template <class T, class U> static T as(U address) {
    assert(address && sizeof(T) == sizeof(address));
    T result;
    memcpy(&result, &address, sizeof(result));
    return result;
}
template <class T> static T field(const void *object, int offset) {
    T result;
    memcpy(&result, static_cast<const char *>(object) + offset, sizeof(result));
    return result;
}
struct Controller {
    void **methods;
    int width, height, rotation, starts;
    static int start(Controller *c) {
        ++c->starts;
        return 0;
    }
    static int setSize(Controller *c, int w, int h) {
        c->width = w;
        c->height = h;
        return 0;
    }
    static int rotate(Controller *c, int degrees) {
        c->rotation = degrees;
        return 0;
    }
};

// Enter the actual recording branch from the key event, without starting
// a camera thread or asking the emulator to open a real capture device.
class Finder : public QWidget {
  public:
    int (*start)(void *);
    void *model;
    void keyPressEvent(QKeyEvent *event) {
        assert(event->key() == KEYCODE_CENTER_SELECT);
        assert(start(model) == 1);
    }
};

// A separate top-level view keeps the real camera service dialog hidden.
// Do not invoke its showEvent, which would start the physical camera.
class VideoView : public QWidget {
  public:
    explicit VideoView(QWidget *parent) : QWidget(parent, 0, Qt::WType_TopLevel) {}
    const char *className() const { return "CAM_UI_VideoViewfinderView"; }
};
static void testInnerDisplay(QDialog *dialog, void *lib, void *create, void *preview) {
    VideoView view(dialog);
    view.resize(240, 320);
    typedef void (*WidgetCtor)(void *, QWidget *, void *);
    QWidget *finder = static_cast<QWidget *>(::operator new(252));
    as<WidgetCtor>(static_cast<char *>(create) + (0x42e55c4c - 0x42e52c18))(finder, &view, preview);
    assert(!strcmp(finder->className(), "CAM_UI_VFWidget"));
    finder->setGeometry(0, 0, 240, 320);
    view.show();
    finder->show();
    qApp->processEvents();
    assert(finder->isVisible() && !dialog->isVisible());
    const QPixmap notice = QPixmap::grabWidget(finder);
    assert(notice.width() == 240 && notice.height() == 320 && notice.depth() == 24);
    int light = 0;
    for (int y = 0; y < 320; ++y)
        for (int x = 0; x < 240; ++x)
            light += notice.scanLine(y)[x * 3] != 0;
    fprintf(stderr, "PREVIEW label pixels=%d\n", light);
    assert(light > 100 && light < 10000);
    typedef void *(*Get)(void *);
    typedef void (*Publish)(void *);
    for (int i = 0; i < 3; ++i) {
        void *slot = as<void *(*)(void *, bool)>(dlsym(lib, "_ZN9CAM_UI_VF11grabBufferWEb"))(preview, false);
        assert(slot);
        void *image = as<Get>(dlsym(lib, "_ZN17CAM_CORE_VFBuffer8getImageEv"))(slot);
        void *pixels = as<Get>(dlsym(lib, "_ZNK9CAM_Image4dataEv"))(image);
        assert(pixels && as<int (*)(void *)>(dlsym(lib, "_ZNK9CAM_Image7dataLenEv"))(image) == 240 * 320 * 3);
        memset(pixels, 60 * (i + 1), 240 * 320 * 3);
        as<Publish>(dlsym(lib, "_ZN9CAM_UI_VF12notifyUpdateEv"))(preview);
        qApp->processEvents();
        const QPixmap current = QPixmap::grabWidget(finder);
        for (int y = 0; y < 320; ++y)
            assert(!memcmp(current.scanLine(y), notice.scanLine(y), 720));
    }
    delete finder;
}

static void recordBars(void *lib, void *recorder, int w, int h, int degrees) {
    typedef void (*Construct)(void *, int);
    typedef int (*SetImage)(void *, int, int, int, unsigned char *, unsigned char *,
                            unsigned char *, int, int);
    typedef int (*Rotate)(void *, void *, int);
    typedef void (*Destroy)(void *);
    void *constructor = dlsym(lib, "_ZN9CAM_ImageC1Ei");
    SetImage set = as<SetImage>(dlsym(lib,
        "_ZN9CAM_Image8setImageE16_CAM_IMG_FMTTYPE13_CAM_IMG_SIZEPhS2_S2_ii"));
    Rotate rotate = as<Rotate>(static_cast<char *>(constructor) + (0x42a4ab34 - 0x42a439a0));
    unsigned long sensor[50] = {0}, image[50] = {0};
    as<Construct>(constructor)(sensor, 1);
    as<Construct>(constructor)(image, 1);
    const int n = w * h;
    unsigned char *input = new unsigned char[3 * n], *output = new unsigned char[3 * n];
    memset(input, 128, 3 * n);
    memset(output, 128, 3 * n);
    // Each horizontal band on the portrait sensor becomes a vertical band
    // in the recorded picture. Check every luma pixel, including both edges.
    for (int row = 0; row < w; ++row)
        memset(input + row * h, 25 + (w - 1 - row) / (w / 8) * 26, h);
    assert(!set(sensor, 0xce, h, w, input, input + n, input + n * 3 / 2, h, h / 2));
    assert(!set(image, 0xce, w, h, output, output + n, output + n * 3 / 2, w, w / 2));
    assert(!rotate(sensor, image, degrees));
    for (int y = 0; y < h; ++y)
        for (int x = 0; x < w; ++x)
            assert(output[y * w + x] == 25 + x / (w / 8) * 26);

    void *sink = field<void *>(recorder, 12);
    assert(sink);
    typedef int (*Encode)(void *, void *);
    Encode encode = as<Encode>(field<void **>(sink, 0)[2]);
    void **table = static_cast<void **>(dlsym(lib, "_ZTV15CAM_CORE_VidBuf"));
    assert(table && sizeof(QTime) == 4);
    unsigned long frame[4] = {reinterpret_cast<unsigned long>(table + 2), 0, 0,
                              reinterpret_cast<unsigned long>(image)};
    const QTime now = QTime::currentTime();
    for (int i = 0; i < 25; ++i) {
        QTime t = now.addMSecs(i * 67);
        memcpy(&frame[1], &t, sizeof(t));
        assert(encode(sink, frame) >= 0);
    }
    as<Destroy>(dlsym(lib, "_ZN15CAM_3GPRecorder5closeEv"))(recorder);
    as<Destroy>(dlsym(lib, "_ZN9CAM_ImageD1Ev"))(image);
    as<Destroy>(dlsym(lib, "_ZN9CAM_ImageD1Ev"))(sensor);
    delete[] output;
    delete[] input;
}
int main(int argc, char **argv) {
    if (!getenv("V8_QWS_LOCAL_ONLY"))
        return 3;
    assert(!access("/ezxlocal/download/appwrite/setup/ezx_camera.cfg", R_OK));
    ZApplication app(argc, argv, QApplication::GuiServer);
    UTIL_SetPowerOnHandleStatus(10);
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    UTIL_SetKeypadLockStatus(false);
    QWidget parent;
    void *lib = dlopen("libezxcamera.so.1", RTLD_NOW | RTLD_GLOBAL);
    assert(lib && sizeof(void *) == 4);
    typedef QDialog *(*Create)(int, int, QWidget *, const char *, bool, bool, const char *);
    void *create = dlsym(lib, "CreateCameraDlg");
    QDialog *dialog = as<Create>(create)(2, 4 * 1024 * 1024, &parent, "telemotomax-camera", true, false, 0);
    assert(dialog);
    tmm::CameraUiV8 ui(dialog, lib, true);
    assert(ui.valid() && ui.cameraModel());
    char *model = static_cast<char *>(ui.cameraModel());
    const int original = field<int>(model, 0xc8);
    const int idle = field<int>(model, 0x234);
    assert(!ui.recording());
    char *manager = reinterpret_cast<char *>(dialog) + 208;
    assert(ui.setVideoSize(lib, false));
    assert(!field<void *>(model, 0x1ac));
    assert(manager == as<void *(*)()>(dlsym(lib, "camManager"))());
    // Start with the hardware path enabled as on the phone. Use the real
    // firmware viewfinder factory after the same setup as before exec().
    manager[53] = 1;
    assert(ui.enableCover(lib, 30));
    assert(manager[53] == 0);
    typedef void *(*Viewfinder)(void *);
    Viewfinder vf = as<Viewfinder>(static_cast<char *>(create) - (0x42e52c18 - 0x42e112b0));
    void *preview = vf(model);
    assert(preview && field<void *>(model, 0x1ac) == preview);
    void **pixmap = static_cast<void **>(dlsym(lib, "_ZTV15CAM_UI_PixmapVF"));
    assert(pixmap && field<void **>(preview, 0) == pixmap + 2);
    assert(field<void *>(preview, 120) == preview && field<int>(preview, 124) == QEvent::User);
    testInnerDisplay(dialog, lib, create, preview);
    fprintf(stderr, "PREVIEW PASS: firmware created %s\n", static_cast<QObject *>(preview)->className());
    void *methods[15] = {0};
    methods[2] = as<void *>(&Controller::start);
    methods[12] = as<void *>(&Controller::setSize);
    methods[14] = as<void *>(&Controller::rotate);
    Controller ctl = {methods, 0, 0, 0, 0};
    unsigned long engine[0x90 / 4] = {0};
    typedef void (*Action)(void *);
    as<Action>(dlsym(lib, "_ZN10CAM_EngineC1Ev"))(engine);
    engine[0x70 / 4] = reinterpret_cast<unsigned long>(&ctl);
    void *enginePtr = engine;
    assert(!field<void *>(model, 0x198));
    memcpy(model + 0x198, &enginePtr, sizeof(enginePtr));
    Finder finder;
    finder.model = model;
    finder.start = as<int (*)(void *)>(static_cast<char *>(create) - (0x42e52c18 - 0x42e12284));
    for (int i = 0; i < 3; ++i) {
        const bool compact = i == 1;
        const char *path = compact ? "/state/qvga.3gp" : i ? "/state/cif-closed.3gp" : "/state/cif.3gp";
        typedef void (*Name)(void *, const char *);
        as<Name>(dlsym(lib, "SetCameraFileName"))(dialog, path);
        assert(ui.setVideoSize(lib, compact));
        as<Action>(dlsym(lib, "_ZN10CAM_UI_Dlg21setMaxVideoResolutionEv"))(dialog);
        assert(field<int>(model, 0xc8) == (compact ? 0 : 1));
        // Simulate a different saved mode reloaded by Show before shutter.
        const int other = compact ? 1 : 0;
        memcpy(model + 0xc8, &other, sizeof(other));
        ctl.width = ctl.height = ctl.rotation = 0;
        assert(ui.shoot(&finder, false));
        assert(ctl.starts == i + 1 && ctl.rotation == 90);
        assert(ctl.width == (compact ? 240 : 288) && ctl.height == (compact ? 320 : 352));
        void *recorder = field<void *>(model, 0x1a0);
        assert(recorder);
        recordBars(lib, recorder, ctl.height, ctl.width, ctl.rotation);
        // Every new recording in TeleMotoMax gets a fresh camera dialog
        // and recorder. Reusing a closed muxer can skip the first keyframe.
        as<Action>(field<void **>(recorder, 0)[1])(recorder);
        memset(model + 0x1a0, 0, sizeof(void *));
        engine[0x60 / 4] = 0;
        // Simulate the idle notification normally sent by the hardware thread.
        memcpy(model + 0x234, &idle, sizeof(idle));
        unsigned w, h;
        tmm::CameraVideoInfo details;
        assert(copyCameraFixture(path, i == 2, w, h, &details));
        assert(details.frames > 0 && details.frames <= 25 &&
               details.fpsTenths >= 140 && details.fpsTenths <= 160);
        assert(w == unsigned(ctl.height) && h == unsigned(ctl.width));
        fprintf(stderr, "CAMERA SIZE saved=%d sensor=%dx%d 3GP %ux%u rot=%d\n",
                original, ctl.width, ctl.height, w, h, i == 2 ? 180 : 0);
    }
    ui.detach();
    assert(field<int>(model, 0xc8) == original);
    fprintf(stderr, "CAMERA SIZE PASS: native CIF, QVGA, CIF rotated and setting restored\n");
    // This isolated process owns the test controller and pre-built engine.
    // Do not ask DestroyCameraDlg to shut down a hardware thread.
    _exit(0);
}
