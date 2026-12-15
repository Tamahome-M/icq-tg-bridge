// Real V8 Qt/metaobjects; camera widgets and completed shots are fixtures.
// This verifies key routing/result ownership, not physical camera operation.
#include "zapplication_v8.h"
#include <qdialog.h>
#include <qevent.h>
#include <qmetaobject.h>
#include <qguardedptr.h>
#include <qpixmap.h>
#include <qdatetime.h>
#define private public
#include "camera_ui_v8.h"
#include "camera_cover.h"
#undef private
#include <ZKeyDef.h>
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <linux/fb.h>
#include <linux/motfb.h>
extern "C" void UTIL_SetPowerOnHandleStatus(int);
extern "C" void UTIL_SetFlipStatus(int);
extern "C" void UTIL_SetKeypadLockStatus(bool);
// Only the physical panel and its ioctls are emulated. Exercise real mmap,
// including a non-aligned start of the CLI region of the shared framebuffer.
static const int prefix = 1232, frameBytes = 720 * 320;
static int backing = -1, panelFd, updates;
static bool swapped, badSize, refuseUpdate;
// Let the firmware build both real OverlayVF buffer layouts. Only its LCD
// device is substituted, and these exports are confined to this test ELF.
static unsigned char lcd[2][frameBytes];
static int rgbLayer, layerSaved[3];
extern "C" int _ZN9QLCDLayer4openEv(int *layer) {
    layerSaved[0] = layer[7];
    layerSaved[1] = layer[8];
    layerSaved[2] = layer[11];
    layer[7] = 240 * 320;
    layer[8] = 240 * 320 * 3 / 2;
    layer[11] = rgbLayer;
    return 1;
}
extern "C" unsigned char *_ZN9QLCDLayer4baseEv(void *) { return lcd[0]; }
extern "C" unsigned char *_ZN9QLCDLayer4backEv(void *) { return lcd[1]; }
extern "C" void _ZN9QLCDLayer4flipEv(void *) {}
extern "C" void _ZN9QLCDLayer11resetRegionEiiii(void *, int, int, int, int) {}
extern "C" void _ZN9QLCDLayer5closeEv(int *layer) {
    layer[7] = layerSaved[0];
    layer[8] = layerSaved[1];
    layer[11] = layerSaved[2];
}
extern "C" int __wrap_open64(const char *path, int flags) {
    assert(!strcmp(path, "/dev/fb/2"));
    if (flags == O_RDONLY && backing < 0) {
        errno = EACCES;
        return -1;
    }
    assert(flags == O_RDONLY || flags == O_RDWR);
    assert(backing >= 0);
    return panelFd = dup(backing);
}
extern "C" int __wrap_ioctl(int fd, unsigned long cmd, unsigned long arg) {
    assert(fd == panelFd);
    if (cmd == FBIOGET_FSCREENINFO) {
        fb_fix_screeninfo *fix = reinterpret_cast<fb_fix_screeninfo *>(arg);
        strcpy(fix->id, "DISP3 BG");
        fix->smem_start = 0x100000 + prefix;
        fix->smem_len = frameBytes - (badSize ? 1 : 0);
        fix->line_length = 720;
    } else if (cmd == FBIOGET_VSCREENINFO) {
        fb_var_screeninfo *var = reinterpret_cast<fb_var_screeninfo *>(arg);
        var->xres = 240;
        var->yres = 320;
        var->bits_per_pixel = 24;
        var->red.offset = 12;
        var->green.offset = 6;
        var->red.length = var->green.length = var->blue.length = 6;
    } else if (cmd == FBIOGET_CURRENT_PANEL)
        *reinterpret_cast<unsigned long *>(arg) = swapped ? MAIN_PANEL : CLI_PANEL;
    else {
        assert(cmd == 0x40044dea && arg == UPDATE_STATIC_IMAGE);
        if (refuseUpdate) {
            errno = EIO;
            return -1;
        }
        ++updates;
    }
    return 0;
}
namespace {
template <class T> T fn(void *value) {
    T result;
    memcpy(&result, &value, sizeof(result));
    return result;
}
union ModelStorage {
    void *alignment;
    unsigned char bytes[640];
} model;
unsigned accepted, cancelled, photoInserts;
class FixtureDialog : public QDialog {
    // Space for the native current-frame field in the detached-view test.
    char nativeLayout_[400];

  public:
    void finish(bool acceptResult) {
        if (acceptResult)
            accept();
        else
            reject();
    }
};
void *fixtureModel(void *) {
    return model.bytes;
}
void setState(int value) {
    memcpy(model.bytes + 564, &value, sizeof(value));
}
void acceptDialog(void *value) {
    ++accepted;
    static_cast<FixtureDialog *>(value)->finish(true);
}
void cancelDialog(void *value) {
    ++cancelled;
    static_cast<FixtureDialog *>(value)->finish(false);
}
class PhotoView : public QWidget {
  public:
    unsigned presses, releases;
    explicit PhotoView(QWidget *parent) : QWidget(parent), presses(0), releases(0) {}
    const char *className() const {
        return "CAM_UI_PhotoViewfinderView";
    }

  protected:
    void keyPressEvent(QKeyEvent *event) {
        if (event->key() == KEYCODE_CENTER_SELECT)
            ++presses;
    }
    void keyReleaseEvent(QKeyEvent *event) {
        if (event->key() == KEYCODE_CENTER_SELECT)
            ++releases;
    }
};
class VideoView : public PhotoView {
  public:
    unsigned stops;
    explicit VideoView(QWidget *parent) : PhotoView(parent), stops(0) {}
    const char *className() const {
        return "CAM_UI_VideoViewfinderView";
    }
    QMetaObject *metaObject() const {
        static QMetaObject *meta = 0;
        if (!meta) {
            QWidget::staticMetaObject();
            QMetaData *method = QMetaObject::new_metadata(1);
            method[0].name = "capturePauseLimitedTimeSlot()";
            method[0].ptr = static_cast<QMember>(&VideoView::stop);
            meta = QMetaObject::new_metaobject("CameraVideoFixture", "QWidget", method, 1, 0, 0);
        }
        return meta;
    }
    void stop() {
        ++stops;
        setState(0);
    }

  protected:
    void keyPressEvent(QKeyEvent *event) {
        PhotoView::keyPressEvent(event);
        if (event->key() == KEYCODE_CENTER_SELECT)
            setState(2);
    }
};
class InsertView : public QWidget {
    bool video_;

  public:
    InsertView(QWidget *parent, bool video) : QWidget(parent), video_(video) {}
    const char *className() const {
        return video_ ? "CAM_UI_VideoInsertView" : "CAM_UI_PhotoInsertView";
    }
    QMetaObject *metaObject() const {
        static QMetaObject *meta = 0;
        if (!meta) {
            QWidget::staticMetaObject();
            QMetaData *method = QMetaObject::new_metadata(1);
            method[0].name = "insertSlot()";
            method[0].ptr = static_cast<QMember>(&InsertView::insert);
            meta = QMetaObject::new_metaobject("CameraInsertFixture", "QWidget", method, 1, 0, 0);
        }
        return meta;
    }
    void insert() {
        ++photoInserts;
        acceptDialog(parent());
    }
};
class VideoPreview : public QWidget {
  public:
    explicit VideoPreview(QWidget *parent) : QWidget(parent) {}
    const char *className() const {
        return "CAM_UI_VideoPreviewView";
    }
};
void key(QWidget &widget, int code, bool pressed, bool repeat = false) {
    QKeyEvent event(pressed ? QEvent::KeyPress : QEvent::KeyRelease, code, 0, 0, QString::null,
                    repeat);
    QApplication::sendEvent(&widget, &event);
}
void drain() {
    for (unsigned i = 0; i < 10; ++i) {
        qApp->processEvents();
        usleep(1000);
    }
}
void enableFixture(tmm::CameraUiV8 &ui, void **nativeModelTable) {
    assert(!ui.valid()); // A generic test QDialog must fail the real ABI guard.
    ui.valid_ = true;
    ui.done_ = acceptDialog;
    ui.cancel_ = cancelDialog;
    ui.model_ = fixtureModel;
    ui.modelVtable_ = nativeModelTable;
    qApp->installEventFilter(&ui);
}
QMetaObject *nativeMeta(void *library, const char *tableName) {
    void **table = static_cast<void **>(dlsym(library, tableName));
    assert(table);
    // V8 vtable getter is a static metadata thunk and does not dereference this.
    // No camera/widget constructor or hardware operation is called here.
    return fn<QMetaObject *(*)(void *)>(table[6])(0);
}
template <class T> T symbol(void *lib, const char *name) {
    void *p = dlsym(lib, name);
    assert(p);
    return fn<T>(p);
}
typedef void (*Action)(void *);
typedef void *(*Get)(void *);
// The video dialog can change the display range at shutter time without
// reallocating the 240x320 pixmaps. Leave the old pixels outside it intact.
unsigned char *publishFrame(void *lib, void *vf, int w, int h, int marker) {
    void *buffer = symbol<void *(*)(void *, bool)>(lib, "_ZN9CAM_UI_VF11grabBufferWEb")(vf, false);
    assert(buffer);
    void *image = symbol<Get>(lib, "_ZN17CAM_CORE_VFBuffer8getImageEv")(buffer);
    unsigned char *pixels = static_cast<unsigned char *>(symbol<Get>(lib, "_ZNK9CAM_Image4dataEv")(image));
    assert(pixels && symbol<int (*)(void *)>(lib, "_ZNK9CAM_Image7dataLenEv")(image) == h * 720);
    for (int y = 0; y < h; ++y)
        for (int x = 0; x < w; ++x) {
            unsigned char *p = pixels + y * 720 + x * 3;
            p[0] = x;
            p[1] = y;
            p[2] = marker;
        }
    symbol<Action>(lib, "_ZN9CAM_UI_VF12notifyUpdateEv")(vf);
    return pixels;
}
void checkRange(const QPixmap &picture, int x0, int y0, int side, int marker, bool closed) {
    for (int y = 0; y < 216; ++y) {
        const unsigned char *p = picture.scanLine(52 + y) + 12 * 3;
        for (int x = 0; x < 216; ++x, p += 3) {
            int sx = (2 * x + 1) * side / 432, sy = (2 * y + 1) * side / 432;
            assert(p[2] == marker);
            assert(p[0] == x0 + (closed ? sx : side - 1 - sx));
            assert(p[1] == y0 + (closed ? side - 1 - sy : sy));
        }
    }
}
// A centered crop of an even-width YUV422 frame can start on the second
// pixel of a chroma pair. Give every pair different U and V values.
void croppedYuvTest() {
    tmm::CameraCover cover(30);
    assert(cover.prepareFrame() && cover.frame_.depth() == 24);
    const int w = 18, h = 11, yPitch = 24, uvPitch = 13;
    unsigned char yPixels[yPitch * h], uPixels[uvPitch * h], vPixels[uvPitch * h];
    for (int y = 0; y < h; ++y) {
        for (int x = 0; x < w; ++x)
            yPixels[y * yPitch + x] = 110 + y;
        for (int x = 0; x < w / 2; ++x) {
            uPixels[y * uvPitch + x] = 94 + x * 7;
            vPixels[y * uvPitch + x] = 158 - x * 5;
        }
    }
    struct PlaneData { unsigned char *data; int length, stride, width, height; };
    PlaneData planes[] = {{yPixels, sizeof(yPixels), yPitch, w, h},
                          {uPixels, sizeof(uPixels), uvPitch, w / 2, h},
                          {vPixels, sizeof(vPixels), uvPitch, w / 2, h}};
    unsigned long image[52] = {0};
    const int fmt = 0xce;
    unsigned char *fields = reinterpret_cast<unsigned char *>(image);
    fields[12] = 1;
    memcpy(fields + 0x28, &w, 4);
    memcpy(fields + 0x2c, &h, 4);
    memcpy(fields + 0x30, &fmt, 4);
    for (int i = 0; i < 3; ++i) {
        PlaneData *p = &planes[i];
        memcpy(fields + 0xbc + 4 * i, &p, 4);
    }
    assert(cover.copyImage(image));
    // 11 luma and six samples from each chroma plane, for 11 source rows.
    assert(cover.rows_.size() == 11 * (11 + 2 * 6));
    for (int y = 0; y < 216; ++y) {
        const unsigned char *dst = cover.frame_.scanLine(52 + y) + 3 * 12;
        const int sy = (2 * y + 1) * h / 432;
        for (int x = 0; x < 216; ++x, dst += 3) {
            const int sx = 3 + h - 1 - (2 * x + 1) * h / 432;
            const int luma = 298 * (yPixels[sy * yPitch + sx] - 16) + 128;
            const int u = uPixels[sy * uvPitch + sx / 2] - 128;
            const int v = vPixels[sy * uvPitch + sx / 2] - 128;
            const unsigned r = (luma + 409 * v) >> 10;
            const unsigned g = (luma - 100 * u - 208 * v) >> 10;
            const unsigned b = (luma + 516 * u) >> 10;
            const unsigned expected = 0xfc0000 | (r << 12) | (g << 6) | b;
            assert(unsigned(dst[0] | dst[1] << 8 | dst[2] << 16) == expected);
        }
    }
}
// Compare packed 16/24-bit rows with the scalar mapping. Include the exact
// 216-pixel folded crop, both directions and the overlay's forced alpha bits.
void rgbRowsTest() {
    const int widths[] = {1, 144, 200, 216, 224, 240, 640};
    unsigned char src[640 * 3], out[tmm::CameraCrop::Side * 3 + 2];
    for (unsigned i = 0; i < sizeof(src); ++i)
        src[i] = static_cast<unsigned char>(i * 17 + i / 7);
    for (unsigned w = 0; w < sizeof(widths) / sizeof(widths[0]); ++w)
        for (int folded = 0; folded < 2; ++folded) {
            tmm::CameraCrop crop;
            crop.set(widths[w], widths[w], folded != 0);
            for (int mode = 0; mode < 3; ++mode) {
                const int bytes = mode == 0 ? 2 : 3;
                memset(out, 0xeb, sizeof(out));
                if (mode == 0)
                    crop.copyRgbRow<2, false>(src, out + 1);
                else if (mode == 1)
                    crop.copyRgbRow<3, false>(src, out + 1);
                else
                    crop.copyRgbRow<3, true>(src, out + 1);
                for (int x = 0; x < crop.Side; ++x)
                    for (int b = 0; b < bytes; ++b) {
                        unsigned char expected = src[crop.x[x] * bytes + b];
                        if (mode == 2 && b == 2)
                            expected |= 0xfc;
                        assert(out[1 + x * bytes + b] == expected);
                    }
                assert(out[0] == 0xeb && out[1 + crop.Side * bytes] == 0xeb);
            }
        }
}
void pixmapRangeTest(void *lib, void *vf) {
    rgbRowsTest();
    croppedYuvTest();
    tmm::CameraCover cover(30);
    assert(cover.load(lib));
    Action begin = symbol<Action>(lib, "_ZN3CLI17BaseFeatureClient12sessionBeganEv");
    typedef void (*Receive)(void *, int, int);
    Receive receive = symbol<Receive>(lib, "_ZN3CLI12CameraClient10getMessageEii");
    typedef void (*SetRange)(void *, int, int, int, int);
    SetRange setRange = symbol<SetRange>(lib, "_ZN15CAM_UI_PixmapVF15setDisplayRangeEiiii");
    UTIL_SetFlipStatus(SYSTEM_FLIP_CLOSE);
    assert(cover.open());
    begin(cover.client_);
    setRange(vf, 8, 12, 224, 268);
    publishFrame(lib, vf, 224, 268, 252);
    assert(cover.tick(model.bytes, false) && cover.waiting_);
    receive(cover.client_, 25, 0);
    checkRange(cover.shared_, 0, 22, 224, 252, true);
    setRange(vf, 0, 0, 240, 200);
    publishFrame(lib, vf, 240, 200, 253);
    assert(cover.tick(model.bytes, true) && cover.waiting_);
    receive(cover.client_, 25, 0);
    checkRange(cover.shared_, 20, 0, 200, 253, true);
    assert(cover.status().contains("240x200") && cover.status().contains("prev=224x268"));
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    cover.close();
    assert(cover.prepareFrame() && cover.copyFrame(model.bytes));
    checkRange(cover.frame_, 20, 0, 200, 253, false);
    setRange(vf, 48, 72, 144, 176);
    publishFrame(lib, vf, 144, 176, 254);
    assert(cover.copyFrame(model.bytes));
    checkRange(cover.frame_, 0, 16, 144, 254, false);
    // A shifted range can legitimately touch the last scanline. Reject a
    // range crossing either edge and release its read lock on each failure.
    setRange(vf, 96, 144, 144, 176);
    publishFrame(lib, vf, 144, 176, 255);
    assert(cover.copyFrame(model.bytes));
    checkRange(cover.frame_, 0, 16, 144, 255, false);
    symbol<Action>(lib, "_ZN9CAM_UI_VF11grabBufferREv")(vf);
    unsigned char *slot = static_cast<unsigned char *>(symbol<Get>(lib, "_ZN9CAM_UI_VF9getImageREv")(vf));
    symbol<Action>(lib, "_ZN9CAM_UI_VF14releaseBufferREv")(vf);
    // This test is the only producer. Simulate inconsistent CAM_Image fields.
    const int edits[][2] = {
        {0x54, 3}, {0x54, 720}, // one pixel past the right edge, one row past the bottom
        {0x54, -1}, {0x44, -4}, // unaligned origin, inconsistent pitch
        {0x58, -(720 - 144 * 3) - 1} // one byte short of the last active pixel
    };
    for (unsigned i = 0; i < sizeof(edits) / sizeof(edits[0]); ++i) {
        unsigned original;
        memcpy(&original, slot + edits[i][0], 4);
        unsigned changed = original + edits[i][1];
        memcpy(slot + edits[i][0], &changed, 4);
        assert(!cover.copyFrame(model.bytes));
        memcpy(slot + edits[i][0], &original, 4);
    }
    assert(cover.copyFrame(model.bytes));
}
void saveSurface(QPixmap &output, const char *path) {
    FILE *file = fopen(path, "wb");
    assert(file);
    for (int y = 0; y < output.height(); ++y)
        assert(fwrite(output.scanLine(y), 1, 720, file) == 720);
    assert(fclose(file) == 0);
}
void openLidTest(void *lib, tmm::CameraUiV8 &ui, QDialog &dialog) {
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    char name[] = "/state/open-fb2-XXXXXX";
    backing = mkstemp(name);
    assert(backing >= 0 && !unlink(name) && !ftruncate(backing, prefix + frameBytes));
    for (rgbLayer = 0; rgbLayer < 2; ++rgbLayer) {
        unsigned long vf[32] = {0};
        symbol<void (*)(void *, QObject *)>(lib, "_ZN16CAM_UI_OverlayVFC1EP7QObject")(vf, &dialog);
        symbol<void (*)(void *, int, int, int, int)>(
            lib, "_ZN16CAM_UI_OverlayVF15setDisplayRangeEiiii")(vf, 8, 12, 224, 268);
        void *ptr = vf;
        memcpy(model.bytes + 0x1ac, &ptr, 4);
        memcpy(model.bytes + 0x204, &ptr, 4);
        for (int i = 0; i < 2; ++i) {
            memset(lcd[i], 128, frameBytes);
            // With this crop the rightmost pixel of row 34 becomes the
            // top-left corner. Mark both hardware pages with a white pixel.
            int pos = 34 * 240 + 231;
            if (rgbLayer)
                memset(lcd[i] + pos * 3, 255, 3);
            else
                lcd[i][pos] = 235;
        }
        symbol<Action>(lib, "_ZN16CAM_UI_OverlayVF12notifyUpdateEv")(vf);
        assert(ui.pollCover() && !ui.coverActive() && !ui.recording());
        fprintf(stderr, "OPEN LID %s\n", ui.coverStatus().utf8().data());
        assert(ui.coverStatus().contains(rgbLayer ? "overlay 6a 224x268" : "overlay ce 224x268"));
        assert(ui.coverStatus().contains("fb2=ok") && updates == 1);
        assert(ui.cover_->frame_.scanLine(52)[12 * 3] == 255);
        if (rgbLayer)
            saveSurface(ui.cover_->frame_, "/state/open.rgba6666");
        if (rgbLayer) {
            UTIL_SetFlipStatus(SYSTEM_FLIP_CLOSE);
            assert(ui.setCoverClosed(true));
            symbol<Action>(lib, "_ZN3CLI17BaseFeatureClient12sessionBeganEv")(ui.cover_->client_);
            assert(ui.pollCover() && ui.cover_->waiting_ && ui.cover_->sentFrame_);
            assert(ui.cover_->shared_.scanLine(267)[227 * 3] == 255);
            symbol<void (*)(void *, int, int)>(lib, "_ZN3CLI12CameraClient10getMessageEii")(
                ui.cover_->client_, 25, 0);
            assert(ui.cover_->shown_ && !ui.recording() && updates == 1);
            UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
            assert(ui.setCoverClosed(false));
        } else {
            ui.cover_->close();
            assert(updates == 2);
        }
        updates = 0;
        symbol<Action>(lib, "_ZN16CAM_UI_OverlayVFD1Ev")(vf);
    }
    close(backing);
    backing = -1;
    memset(model.bytes + 0x204, 0xa5, 4);
}
// Stock firmware VF producer and a second consumer of the named surface.
// The radio, sensor, encoder and openwindow process are not emulated.
class FinderWidget : public QWidget {
  public:
    int paints;
    explicit FinderWidget(QWidget *parent) : QWidget(parent), paints(0) {}
    const char *className() const { return "CAM_UI_VFWidget"; }
    void paintEvent(QPaintEvent *) { ++paints; }
};
void coverTest(void *lib, void **modelTable) {
    FixtureDialog dialog;
    VideoView view(&dialog);
    dialog.show();
    view.show();
    tmm::CameraUiV8 ui(&dialog, lib, true);
    enableFixture(ui, modelTable);
    assert(!ui.coverActive() && !ui.setCoverClosed(true));
    memcpy(&ui.dialogVtable_, &dialog, 4);
    void *frame[2] = {0, &view};
    void *framePointer = frame;
    memcpy(reinterpret_cast<char *>(&dialog) + 264, &framePointer, 4);
    assert(ui.viewfinder(&dialog) == &view);
    FinderWidget finder(&view), unrelated(0);
    QPaintEvent paint(finder.rect());
    QApplication::sendEvent(&finder, &paint);
    assert(finder.paints == 1); // Standard inner VF with the preference off.
    assert(nativeMeta(lib, "_ZTV10CAM_UI_Dlg")->slot("flipStatusChanged(int)", true));
    ui.cover_ = new tmm::CameraCover(30);
    tmm::CameraCover &cover = *ui.cover_;
    assert(cover.load(lib));
    // No live paint while waiting for the first frame or forwarding the shutter.
    assert(cover.outerOnly() && !cover.sentFrame_);
    QApplication::sendEvent(&finder, &paint);
    ui.sendingKey_ = true;
    QApplication::sendEvent(&finder, &paint);
    ui.sendingKey_ = false;
    assert(finder.paints == 1);
    openLidTest(lib, ui, dialog);
    Action begin = symbol<Action>(lib, "_ZN3CLI17BaseFeatureClient12sessionBeganEv");
    typedef void (*Receive)(void *, int, int);
    Receive receive = symbol<Receive>(lib, "_ZN3CLI12CameraClient10getMessageEii");
    UTIL_SetFlipStatus(SYSTEM_FLIP_CLOSE);
    assert(ui.setCoverClosed(true) && ui.coverActive());
    assert(view.presses == 0 && !ui.recording());
    // A second producer must neither overwrite nor remove this session.
    tmm::CameraCover other(30);
    assert(other.load(lib) && !other.open());
    begin(cover.client_);
    assert(cover.ready_);
    memset(model.bytes + 0x1ac, 0, 4);
    assert(!cover.copyFrame(model.bytes) && cover.status().contains("switch-vf"));
    memset(model.bytes + 0x204, 0, 4); // The camera has not published a VF yet.
    assert(ui.pollCover() && cover.waiting_ && !cover.sentFrame_);
    receive(cover.client_, 25, 0); // A rendered waiting message is not a preview.
    assert(!cover.shown_ && !cover.waiting_);
    cover.lastSend_ -= 600;
    assert(ui.pollCover() && !cover.waiting_ && cover.configured_);
    receive(cover.client_, 20, 0);
    assert(!cover.takeShutter()); // No recording before the first visible frame.
    unsigned long vf[32] = {0}, reader[9] = {0};
    symbol<void (*)(void *, QObject *, QObject *, int, int, int, int)>(
        lib, "_ZN15CAM_UI_PixmapVFC1EP7QObjectS1_iiii")(vf, 0, 0, 1000, 240, 320, -1);
    void *ptr = vf;
    memcpy(model.bytes + 0x1ac, &ptr, 4);
    memcpy(model.bytes + 0x204, &ptr, 4);
    // Watch the real PixmapVF signal that normally schedules inner screen paints.
    QObject *producer = reinterpret_cast<QObject *>(vf);
    QWidget watch(&view);
    assert(QObject::connect(producer, SIGNAL(updateVF()), &watch, SLOT(hide())));
    watch.show();
    QCustomEvent frameReady(QEvent::User);
    QApplication::sendEvent(producer, &frameReady);
    assert(!watch.isHidden());
    symbol<void (*)(void *, const QString &)>(lib, "_ZN12QSharePixmapC1ERK7QString")(
        reader, QString("camera_exdisplay"));
    QPixmap output;
    symbol<void (*)(void *, QPixmap &)>(lib, "_ZN12QSharePixmap6attachER7QPixmap")(reader, output);
    assert(output.width() == 240 && output.height() == 320 && output.depth() == 24);
    unsigned long overlay[64] = {0};
    unsigned char luma[4 * 12], cb[4 * 6], cr[4 * 6];
    memset(luma, 16, sizeof(luma));
    memset(cb, 128, sizeof(cb));
    memset(cr, 128, sizeof(cr));
    luma[5] = 235; // mirrored to top left, then rotated to bottom right when folded
    symbol<void (*)(void *, int)>(lib, "_ZN9CAM_ImageC1Ei")(overlay, 0);
    symbol<void (*)(void *, int, int, int, unsigned char *, unsigned char *, unsigned char *, int, int)>(
        lib, "_ZN9CAM_Image8setImageE16_CAM_IMG_FMTTYPE13_CAM_IMG_SIZEPhS2_S2_ii")(
        overlay, 0xce, 8, 4, luma, cb, cr, 12, 6);
    assert(cover.copyImage(overlay));
    assert(cover.frame_.scanLine(267)[227 * 3] == 255 && cover.frame_.scanLine(52)[12 * 3] == 0);
    symbol<Action>(lib, "_ZN9CAM_ImageD1Ev")(overlay);
    unsigned char packed[4 * 36] = {0};
    packed[3 * 5] = 77;
    packed[3 * 5 + 2] = 2;
    packed[36 * 3 + 3 * 2] = 92;
    symbol<void (*)(void *, int)>(lib, "_ZN9CAM_ImageC1Ei")(overlay, 0);
    assert(symbol<int (*)(void *, int, int, int, unsigned char *, int, int)>(
        lib, "_ZN9CAM_Image8setImageE16_CAM_IMG_FMTTYPE13_CAM_IMG_SIZEPhii")(
        overlay, 0x6a, 8, 4, packed, sizeof(packed), 36) == 0);
    assert(cover.copyImage(overlay));
    assert(cover.frame_.scanLine(267)[227 * 3] == 77 && cover.frame_.scanLine(267)[227 * 3 + 2] == 254);
    assert(cover.frame_.scanLine(52)[12 * 3] == 92 && packed[3 * 5 + 2] == 2);
    overlay[0x58 / 4] = 36 * 3 + 23;
    assert(!cover.copyImage(overlay));
    overlay[0x58 / 4] = sizeof(packed);
    overlay[0x44 / 4] = 23;
    assert(!cover.copyImage(overlay));
    overlay[0x44 / 4] = 36;
    symbol<Action>(lib, "_ZN9CAM_ImageD1Ev")(overlay);
    char name[] = "/state/test-fb2-XXXXXX";
    backing = mkstemp(name);
    assert(backing >= 0 && !unlink(name) && !ftruncate(backing, prefix + frameBytes + 1));
    unsigned char *fb = static_cast<unsigned char *>(mmap(0, prefix + frameBytes + 1,
                                  PROT_READ | PROT_WRITE, MAP_SHARED, backing, 0));
    assert(fb != MAP_FAILED);
    memset(fb, 0x77, prefix + frameBytes + 1);
    for (int i = 0; i < 3; ++i) {
        unsigned char *pixels = publishFrame(lib, vf, 240, 320, 252 + i);
        assert(ui.pollCover() && cover.waiting_);
        receive(cover.client_, 25, 0);
        assert(cover.shown_ && !cover.waiting_);
        assert(output.scanLine(52)[12 * 3] == 0 && output.scanLine(52)[12 * 3 + 1] == 23);
        assert(output.scanLine(267)[227 * 3] == 239 && output.scanLine(267)[227 * 3 + 1] == 40);
        assert(output.scanLine(267)[227 * 3 + 2] == 252 + i);
        assert(pixels[0] == 0 && pixels[239 * 3] == 239);
        if (!i) {
            // Only a matching, acknowledged CLI frame can supply the icons.
            assert(!tmm::CameraPanel::copyIndicators(output, cover.frame_));
            for (int row = 0; row < 320; ++row)
                memcpy(fb + prefix + 720 * row, output.scanLine(row), 720);
            assert(!tmm::CameraPanel::copyIndicators(output, cover.frame_));
            fb[prefix + 720 * 12 + 30] = 171;
            fb[prefix + 720 * 12 + 655] = 199;
            swapped = true;
            assert(!tmm::CameraPanel::copyIndicators(output, cover.frame_));
            swapped = false;
            assert(output.scanLine(12)[30] != 171 && !cover.checkedIndicators_);
        } else {
            assert(cover.indicators_ && output.scanLine(12)[30] == 171);
            assert(output.scanLine(12)[655] == 199 && !updates);
        }
    }
    saveSurface(output, "/state/ready.rgba6666");
    unsigned char square[216][216 * 3];
    for (int row = 0; row < 216; ++row)
        memcpy(square[row], output.scanLine(52 + row) + 12 * 3, sizeof(square[row]));
    receive(cover.client_, 20, 0);
    key(view, KEYCODE_IMAGING, true);
    key(view, KEYCODE_IMAGING, false);
    assert(ui.pollCover() && ui.recording() && view.presses == 1);
    assert(ui.startedClosed());
    receive(cover.client_, 20, 0);
    assert(ui.pollCover() && ui.recording() && !view.stops);
    receive(cover.client_, 25, 0);
    assert(ui.pollCover() && cover.recording_);
    receive(cover.client_, 25, 0);
    assert(cover.configured_ && cover.shown_ && !cover.waiting_);
    begin(cover.client_);
    assert(cover.configured_ && cover.shown_);
    // A tick soon after sending must not grab the recorder's VF again.
    memset(model.bytes + 0x1ac, 0, 4);
    cover.panelTime_.start();
    assert(ui.pollCover() && !cover.waiting_ && !cover.misses_);
    memcpy(model.bytes + 0x1ac, &ptr, 4);
    cover.panelTime_ = QTime();
    assert(ui.pollCover() && !cover.waiting_); // identical frame within the same second
    cover.lastAck_ -= 750;
    assert(ui.pollCover() && cover.waiting_); // refresh shutter liveness
    assert(ui.pollCover() && cover.waiting_ && !cover.retries_);
    // The timer can advance while openwindow still owns the shared surface.
    int previousSecond = cover.controlsSecond_;
    cover.elapsed_ = QTime::currentTime().addSecs(-4);
    cover.lastSend_ -= 600;
    assert(ui.pollCover() && cover.waiting_ && cover.retries_ == 1);
    assert(cover.controlsSecond_ == previousSecond && !updates);
    receive(cover.client_, 25, 0);
    // A transient switch of the native viewfinder must not replace a
    // confirmed preview with a placeholder or reconfigure openwindow.
    memset(model.bytes + 0x1ac, 0, 4);
    cover.panelTime_ = QTime();
    assert(ui.pollCover() && ui.recording());
    assert(cover.shown_ && !cover.waiting_ && cover.sentFrame_ && cover.misses_ == 1);
    assert(!memcmp(square[0], output.scanLine(52) + 12 * 3, sizeof(square[0])));
    memcpy(model.bytes + 0x1ac, &ptr, 4);
    cover.elapsed_ = QTime::currentTime().addSecs(-8);
    assert(ui.pollCover() && cover.recording_ && cover.waiting_);
    receive(cover.client_, 25, 0);
    void **head = modelTable + 2;
    memset(model.bytes, 0, 4);
    assert(ui.pollCover() && cover.recording_ && !cover.waiting_);
    memcpy(model.bytes, &head, sizeof(head));
    assert(ui.pollCover() && cover.elapsed_.elapsed() >= 8000);
    receive(cover.client_, 25, 0);
    saveSurface(output, "/state/recording.rgba6666");
    assert(output.scanLine(12)[30] == 171 && output.scanLine(12)[655] == 199 && !updates);
    assert(fb[prefix + 720 * 12 + 30] == 171 && fb[prefix + 720 * 12 + 655] == 199);
    for (int row = 0; row < 216; ++row)
        assert(!memcmp(square[row], output.scanLine(52 + row) + 12 * 3, sizeof(square[row])));
    // 8 s of the 30 s limit should fill just over a quarter of the bar.
    assert(output.scanLine(268)[50 * 3 + 1] != output.scanLine(268)[120 * 3 + 1]);
    receive(cover.client_, 22, 0); // Outer shell hides just before unfolding.
    assert(ui.pollCover() && !cover.ready_ && !cover.takeShutter());
    symbol<Action>(lib, "_ZN12QSharePixmap6detachEv")(reader);
    symbol<Action>(lib, "_ZN12QSharePixmapD1Ev")(reader);
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    assert(ui.setCoverClosed(false) && !ui.coverActive() && ui.recording());
    assert(ui.startedClosed()); // Opening during the clip must not change its orientation.
    assert(!cover.takeShutter());
    assert(!cover.sentFrame_ && cover.outerOnly());
    QApplication::sendEvent(producer, &frameReady);
    assert(!watch.isHidden());
    memset(fb, 0x77, prefix + frameBytes + 1);
    cover.elapsed_ = QTime::currentTime().addSecs(-8);
    assert(ui.pollCover() && !ui.coverActive() && ui.recording() && updates == 1);
    assert(!cover.panelFailed_ && ui.coverStatus().contains("fb2=ok"));
    const int before = finder.paints;
    QApplication::sendEvent(&finder, &paint);
    QApplication::sendEvent(&unrelated, &paint);
    assert(finder.paints == before && unrelated.paints == 1 && ui.recording());
    cover.panelFailed_ = true;
    QApplication::sendEvent(producer, &frameReady);
    assert(watch.isHidden()); // Native updates restored on panel failure.
    QApplication::sendEvent(&finder, &paint);
    assert(finder.paints == before + 1);
    cover.panelFailed_ = false;
    assert(fb[prefix - 1] == 0x77 && fb[prefix + frameBytes] == 0x77);
    assert(fb[prefix + 720 * 267 + 227 * 3] == 239);
    assert(fb[prefix + 720 * 267 + 227 * 3 + 1] == 40);
    assert(fb[prefix + 720 * 52 + 12 * 3] == 0);
    assert(fb[prefix + 720 * 52 + 12 * 3 + 2] == 254);
    assert(!view.stops && view.presses == 1);
    memset(model.bytes + 0x1ac, 0, 4);
    cover.panelTime_ = QTime();
    assert(ui.pollCover() && updates == 1 && ui.recording());
    assert(fb[prefix + 720 * 52 + 12 * 3 + 2] == 254);
    memcpy(model.bytes + 0x1ac, &ptr, 4);
    cover.panelTime_ = QTime();
    cover.elapsed_ = QTime::currentTime().addSecs(-8);
    assert(ui.pollCover() && updates == 1);
    cover.panel_.release();
    assert(updates == 2);
    for (int i = 0; i < prefix + frameBytes + 1; ++i)
        assert(fb[i] == 0x77);
    swapped = true;
    assert(!cover.panel_.present(cover.frame_) && updates == 2);
    swapped = false;
    badSize = true;
    assert(!cover.panel_.present(cover.frame_) && updates == 2);
    badSize = false;
    refuseUpdate = true;
    cover.panelTime_ = QTime();
    assert(ui.pollCover() && cover.panelFailed_ && ui.recording());
    assert(ui.coverStatus().contains("fb2=update/5") && fb[prefix] == 0x77);
    refuseUpdate = false;
    assert(cover.panel_.present(cover.frame_));
    fb[prefix] = 11; // A new system notification owns the outside display.
    assert(!cover.panel_.present(cover.frame_) && fb[prefix] == 11);
    assert(cover.panel_.present(cover.frame_));
    UTIL_SetFlipStatus(SYSTEM_FLIP_CLOSE);
    assert(ui.setCoverClosed(true) && !view.stops);
    assert(fb[prefix] == 11 && !munmap(fb, prefix + frameBytes + 1));
    close(backing);
    backing = -1;
    begin(cover.client_);
    assert(cover.ready_);
    assert(ui.pollCover() && cover.waiting_ && cover.elapsed_.elapsed() >= 8000);
    receive(cover.client_, 25, 0);
    key(view, KEYCODE_SIDE_SELECT, true, true);
    assert(ui.pollCover() && ui.recording());
    // Stop is valid even with an old ACK while the firmware switches buffers.
    cover.lastAck_ -= 5100;
    memset(model.bytes + 0x1ac, 0, 4);
    key(view, KEYCODE_SIDE_SELECT, true);
    key(view, KEYCODE_SIDE_SELECT, false);
    memset(model.bytes, 0, 4);
    assert(ui.pollCover() && view.stops == 0);
    memcpy(model.bytes, &head, sizeof(head));
    assert(ui.pollCover() && !ui.recording() && view.stops == 1);
    memcpy(model.bytes + 0x1ac, &ptr, 4);
    assert(ui.startedClosed());
    cover.lastAck_ = -5100;
    setState(2); // The native slot can return before the recorder changes state.
    assert(ui.pollCover() && view.stops == 1);
    setState(0); // Result view is still queued.
    receive(cover.client_, 20, 0);
    assert(ui.pollCover() && view.presses == 1 && view.stops == 1);
    VideoPreview saved(&dialog);
    saved.show();
    drain();
    assert(dialog.result() == QDialog::Accepted && accepted == 6 && cancelled == 3);
    ui.detach();
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    memset(reinterpret_cast<char *>(&dialog) + 264, 0, 4);
    assert(!ui.coverActive());
    assert(other.open());
    other.lastAck_ = -5100;
    assert(!other.tick(0, false) && !other.takeShutter());
    assert(other.failure() == QString::fromUtf8("Нет связи с экраном"));
    other.close();
    assert(other.open());
    begin(other.client_);
    assert(other.tick(0, false));
    receive(other.client_, 25, 0);
    other.lastAck_ = -5100;
    assert(!other.tick(0, false) && other.failure() == QString::fromUtf8("Нет кадра камеры"));
    other.close();
    assert(other.open());
    begin(other.client_);
    assert(other.tick(model.bytes, false) && other.sentFrame_);
    other.lastAck_ = -5100;
    assert(!other.tick(model.bytes, false));
    assert(other.failure() == QString::fromUtf8("Экран не подтвердил кадр"));
    other.close();
    // A long outage must disarm the shutter, keep a single waiting image
    // and expire even when openwindow is still acknowledging placeholders.
    assert(other.open());
    begin(other.client_);
    assert(other.tick(model.bytes, false));
    receive(other.client_, 25, 0);
    other.lastFrame_ = QTime::currentTime().addSecs(-2);
    assert(other.tick(0, false) && !other.shown_ && other.waiting_);
    receive(other.client_, 25, 0);
    receive(other.client_, 20, 0);
    assert(!other.takeShutter() && other.tick(0, false) && !other.waiting_);
    assert(other.tick(model.bytes, false) && other.waiting_);
    receive(other.client_, 25, 0);
    assert(other.shown_ && other.configured_);
    other.lastFrame_ = QTime::currentTime().addSecs(-2);
    assert(other.tick(0, false));
    receive(other.client_, 25, 0);
    other.lastAck_ = -5100;
    assert(!other.tick(0, false) && other.failure() == QString::fromUtf8("Нет кадра камеры"));
    other.close();
    pixmapRangeTest(lib, vf);
    symbol<Action>(lib, "_ZN15CAM_UI_PixmapVFD1Ev")(vf);
    memset(model.bytes + 0x1ac, 0, 4);
    memset(model.bytes + 0x204, 0, 4);
    fprintf(stderr, "COVER PASS: RGB666/YUV422, stock VF, CLI, open FB2, restore, flips and shutter\n");
}
} // namespace
int main(int argc, char **argv) {
    if (!getenv("V8_QWS_LOCAL_ONLY"))
        return 3;
    ZApplication app(argc, argv, QApplication::GuiServer);
    UTIL_SetPowerOnHandleStatus(10);
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    UTIL_SetKeypadLockStatus(false);
    void *library = dlopen("libezxcamera.so.1", RTLD_NOW | RTLD_GLOBAL);
    assert(library && sizeof(void *) == 4);
    assert(!strcmp(nativeMeta(library, "_ZTV15CAM_UI_VFWidget")->className(), "CAM_UI_VFWidget"));
    QMetaObject *videoMeta = nativeMeta(library, "_ZTV26CAM_UI_VideoViewfinderView");
    assert(!strcmp(videoMeta->className(), "CAM_UI_VideoViewfinderView"));
    QMetaData *stop = videoMeta->slot("capturePauseLimitedTimeSlot()", true);
    assert(stop);
    unsigned code[2];
    memcpy(code, &stop->ptr, sizeof(code));
    unsigned long create = reinterpret_cast<unsigned long>(dlsym(library, "CreateCameraDlg"));
    assert(code[0] - create == 0x42e3258cUL - 0x42e52c18UL && code[1] == 0);
    assert(nativeMeta(library, "_ZTV22CAM_UI_PhotoInsertView")->slot("insertSlot()", true));
    assert(!strcmp(nativeMeta(library, "_ZTV22CAM_UI_VideoInsertView")->className(),
                   "CAM_UI_VideoInsertView"));
    assert(!strcmp(nativeMeta(library, "_ZTV23CAM_UI_VideoPreviewView")->className(),
                   "CAM_UI_VideoPreviewView"));
    void **modelTable = static_cast<void **>(dlsym(library, "_ZTV18CAM_UI_GlobalModel"));
    assert(modelTable);
    memset(model.bytes, 0xa5, sizeof(model.bytes));
    void **modelHead = modelTable + 2;
    memcpy(model.bytes, &modelHead, sizeof(modelHead));
    setState(0);
    {
        FixtureDialog dialog;
        PhotoView view(&dialog);
        dialog.resize(240, 320);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, false);
        enableFixture(ui, modelTable);
        key(view, KEYCODE_5, true);
        key(view, KEYCODE_5, true, true);
        key(view, KEYCODE_5, false);
        assert(view.presses == 1 && view.releases == 1);
        key(view, KEYCODE_CENTER_SELECT, true);
        key(view, KEYCODE_CENTER_SELECT, false);
        assert(view.presses == 2 && view.releases == 2);
        QWidget unrelated;
        InsertView outside(&unrelated, false);
        unrelated.show();
        outside.show();
        drain();
        assert(!accepted);
        InsertView *discarded = new InsertView(&dialog, false);
        discarded->show();
        delete discarded;
        drain();
        assert(!accepted);
        InsertView hidden(&dialog, false);
        hidden.show();
        hidden.hide();
        drain();
        assert(!accepted);
        InsertView saved(&dialog, false);
        saved.show();
        assert(!accepted); // Must leave the native show/capture stack first.
        drain();
        assert(accepted == 1 && photoInserts == 1 && !dialog.isVisible());
        ui.detach();
        key(view, KEYCODE_5, true);
        key(view, KEYCODE_5, false);
        assert(view.presses == 2); // No global key rewriting after detach.
    }
    {
        FixtureDialog dialog;
        VideoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, true);
        enableFixture(ui, modelTable);
        assert(!ui.recording());
        key(view, KEYCODE_5, true);
        key(view, KEYCODE_5, false);
        assert(view.presses == 1 && ui.recording());
        assert(!ui.startedClosed());
        unsigned char before[640];
        memcpy(before, model.bytes, sizeof(before));
        assert(ui.recording());
        assert(!memcmp(before, model.bytes, sizeof(before))); // Native state is read-only.
        key(view, KEYCODE_CENTER_SELECT, true);
        key(view, KEYCODE_CENTER_SELECT, false);
        assert(view.stops == 1 && view.presses == 1 && !ui.recording());
        InsertView saved(&dialog, true);
        saved.show();
        drain();
        assert(accepted == 2);
    }
    {
        FixtureDialog dialog;
        PhotoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, false);
        enableFixture(ui, modelTable);
        key(view, KEYCODE_RSK, true);
        key(view, KEYCODE_RSK, false);
        assert(cancelled == 1 && !dialog.isVisible());
        InsertView late(&dialog, false);
        late.show();
        drain();
        assert(accepted == 2); // A cancelled capture cannot become an upload.
    }
    {
        FixtureDialog dialog;
        VideoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, true);
        enableFixture(ui, modelTable);
        key(view, KEYCODE_5, true);
        key(view, KEYCODE_5, false);
        assert(ui.recording());
        key(view, KEYCODE_5, true);
        key(view, KEYCODE_5, false);
        assert(view.stops == 1 && !ui.recording());
        // This is the actual video-only frame used by CAM_UI_Dlg mode 2.
        VideoPreview saved(&dialog);
        saved.show();
        assert(accepted == 2 && cancelled == 1);
        drain();
        assert(accepted == 3 && cancelled == 1 && dialog.result() == QDialog::Accepted);
    }
    {
        FixtureDialog dialog;
        PhotoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, false);
        enableFixture(ui, modelTable);
        VideoPreview unrelated(&dialog);
        unrelated.show();
        drain();
        assert(accepted == 3 && dialog.isVisible());
        key(view, KEYCODE_CLEAR, true);
        key(view, KEYCODE_CLEAR, false);
        assert(cancelled == 2);
    }
    {
        FixtureDialog dialog;
        VideoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, true);
        enableFixture(ui, modelTable);
        key(view, KEYCODE_5, true);
        key(view, KEYCODE_5, false);
        assert(ui.recording());
        key(view, KEYCODE_RSK, true);
        key(view, KEYCODE_RSK, true, true);
        key(view, KEYCODE_RSK, false);
        assert(view.stops == 1 && !ui.recording() && !ui.heldKey_ && cancelled == 2);
        VideoPreview saved(&dialog);
        saved.show();
        drain();
        assert(accepted == 4 && cancelled == 2 && dialog.result() == QDialog::Accepted);
    }
    {
        FixtureDialog dialog;
        VideoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, true);
        enableFixture(ui, modelTable);
        key(view, KEYCODE_RSK, true);
        key(view, KEYCODE_RSK, false);
        assert(cancelled == 3 && !dialog.isVisible());
    }
    {
        FixtureDialog dialog;
        VideoView detached(0);
        dialog.show();
        detached.show();
        tmm::CameraUiV8 ui(&dialog, library, true);
        enableFixture(ui, modelTable);
        assert(sizeof(QDialog) <= 264 && sizeof(dialog) > 268);
        void **actual = 0;
        memcpy(&actual, &dialog, sizeof(actual));
        ui.dialogVtable_ = actual;
        void *frame[2] = {0, &detached};
        void *framePointer = frame;
        memcpy(reinterpret_cast<char *>(&dialog) + 264, &framePointer, 4);
        assert(ui.activeView() == &detached && ui.owns(&detached));
        key(detached, KEYCODE_5, true);
        key(detached, KEYCODE_5, false);
        key(detached, KEYCODE_RSK, true);
        key(detached, KEYCODE_RSK, false);
        assert(detached.stops == 1 && !ui.recording() && cancelled == 3);
        VideoPreview preview(0);
        preview.show();
        // Native showFrame publishes the active view after Show is delivered.
        frame[1] = &preview;
        drain();
        assert(accepted == 5 && dialog.result() == QDialog::Accepted);
        ui.detach();
        framePointer = 0;
        memcpy(reinterpret_cast<char *>(&dialog) + 264, &framePointer, 4);
    }
    {
        FixtureDialog dialog;
        tmm::CameraUiV8 ui(&dialog, library, false);
        enableFixture(ui, modelTable);
        void **actual = 0;
        memcpy(&actual, &dialog, sizeof(actual));
        ui.dialogVtable_ = actual;
        // A transient/retired native frame must not be inspected for generic
        // Qt events, or for keys once native completion is in progress.
        void *frame = reinterpret_cast<void *>(1);
        memcpy(reinterpret_cast<char *>(&dialog) + 264, &frame, 4);
        QEvent other(QEvent::User);
        QApplication::sendEvent(&dialog, &other);
        ui.finishing_ = true;
        key(dialog, KEYCODE_5, true);
        frame = 0;
        memcpy(reinterpret_cast<char *>(&dialog) + 264, &frame, 4);
    }
    coverTest(library, modelTable);
    for (int busySurface = 0; busySurface < 2; ++busySurface) {
        FixtureDialog dialog;
        VideoView view(&dialog);
        dialog.show();
        view.show();
        tmm::CameraUiV8 ui(&dialog, library, true);
        enableFixture(ui, modelTable);
        memcpy(&ui.dialogVtable_, &dialog, sizeof(void *));
        void *frame[2] = {0, &view};
        void *pointer = frame;
        memcpy(reinterpret_cast<char *>(&dialog) + 264, &pointer, sizeof(pointer));
        ui.cover_ = new tmm::CameraCover(30);
        assert(ui.cover_->load(library));
        tmm::CameraCover other(30);
        UTIL_SetFlipStatus(SYSTEM_FLIP_CLOSE);
        if (busySurface)
            assert(other.load(library) && other.open());
        setState(2);
        assert(ui.setCoverClosed(true));
        if (!busySurface) {
            ui.cover_->lastAck_ = -5100;
            assert(ui.pollCover());
        }
        assert(view.stops == 1 && !ui.recording());
        key(view, KEYCODE_SIDE_SELECT, true);
        assert(ui.pollCover() && view.stops == 1 && view.presses == 0);
        unsigned previous = accepted;
        VideoPreview saved(&dialog);
        saved.show();
        drain();
        assert(dialog.result() == QDialog::Accepted && accepted == previous + 1);
        ui.detach();
        memset(reinterpret_cast<char *>(&dialog) + 264, 0, sizeof(pointer));
    }
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    fprintf(stderr,
            "CAMERA UI PASS: real native stop metadata, scoped Fire/5 start and Fire/5/RSK stop, "
            "repeat "
            "suppression, detached native frame ownership, preview/insert accept, "
            "hide/delete/cancel guards\n");
    return 0;
}
