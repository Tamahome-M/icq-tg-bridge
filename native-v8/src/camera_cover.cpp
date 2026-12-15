#include "camera_cover.h"
#include "ui_language.h"
#include <qpainter.h>
#include <dlfcn.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>

namespace tmm {
namespace {
const int Width = 240, Height = 320, Side = CameraCrop::Side;
const int Left = (Width - Side) / 2, Top = (Height - Side) / 2;
enum CameraCommand { Metadata = 2, Frame = 3, Remaining = 5, Quit = 6, SelfTimer = 7,
                     Overlay = 8, Shutter = 20, Closed = 22, Painted = 25 };

template <class T> bool resolve(void *lib, const char *name, T &fn) {
    void *symbol = dlsym(lib, name);
    std::memcpy(&fn, &symbol, sizeof(fn));
    return symbol != 0;
}
template <class T> T field(const void *p, int offset) {
    T value;
    std::memcpy(&value, static_cast<const char *>(p) + offset, sizeof(value));
    return value;
}
bool dimensions(int w, int h) {
    return w > 0 && h > 0 && w <= 640 && h <= 640;
}
} // namespace

// These layouts and symbols belong to SAedition. Refuse other versions
// before constructing objects or looking inside a viewfinder buffer.
struct CameraCover::Api {
    void (*construct)(void *, QObject *, const char *);
    void (*destruct)(void *);
    void (*begin)(void *);
    void (*end)(void *);
    void (*send)(void *, int, int);
    void (*init)(void *, const QString &);
    void (*deinit)(void *);
    bool (*exists)(void *);
    bool (*create)(void *, int, int, int);
    void (*attach)(void *, QPixmap &);
    void (*detach)(void *);
    void (*destroy)(void *);
    void (*grab)(void *);
    void (*release)(void *);
    QPixmap *(*pixmap)(void *);
    void *(*image)(void *);
    void **pixmapTable, **overlayTable;
};
CameraCover::CameraCover(int seconds)
    : QObject(0), api_(0), client_(0), constructed_(false), created_(false), ready_(false),
      waiting_(false), shown_(false), lost_(false), recording_(false), pending_(false),
      stopping_(false), starting_(false), panelFailed_(false), sentFrame_(false), configured_(false),
      checkedIndicators_(false), indicators_(false), freshFrame_(false),
      source_("-"), cliState_("-"), failure_(0), width_(0), height_(0), format_(0),
      previewWidth_(0), previewHeight_(0),
      limit_(seconds), lastPress_(0), lastSend_(0), lastAck_(0), missingModelSince_(-1),
      controlsSecond_(-2), misses_(0), retries_(0) {}
CameraCover::~CameraCover() {
    close();
    delete api_;
}
bool CameraCover::load(void *lib) {
    if (!lib || sizeof(void *) != 4 || api_)
        return false;
    Api a;
    void *clientTable = 0;
    if (!resolve(lib, "_ZN3CLI12CameraClientC1EP7QObjectPKc", a.construct) ||
        !resolve(lib, "_ZN3CLI12CameraClientD1Ev", a.destruct) ||
        !resolve(lib, "_ZTVN3CLI12CameraClientE", clientTable) ||
        !resolve(lib, "_ZN3CLI17BaseFeatureClient12beginSessionEv", a.begin) ||
        !resolve(lib, "_ZN3CLI17BaseFeatureClient10endSessionEv", a.end) ||
        !resolve(lib, "_ZN3CLI12CameraClient11sendMessageEii", a.send) ||
        !resolve(lib, "_ZN12QSharePixmapC1ERK7QString", a.init) ||
        !resolve(lib, "_ZN12QSharePixmapD1Ev", a.deinit) ||
        !resolve(lib, "_ZN12QSharePixmap6existsEv", a.exists) ||
        !resolve(lib, "_ZN12QSharePixmap6createEiii", a.create) ||
        !resolve(lib, "_ZN12QSharePixmap6attachER7QPixmap", a.attach) ||
        !resolve(lib, "_ZN12QSharePixmap6detachEv", a.detach) ||
        !resolve(lib, "_ZN12QSharePixmap7destroyEv", a.destroy) ||
        !resolve(lib, "_ZN9CAM_UI_VF11grabBufferREv", a.grab) ||
        !resolve(lib, "_ZN9CAM_UI_VF14releaseBufferREv", a.release) ||
        !resolve(lib, "_ZN15CAM_UI_PixmapVF10getPixmapREv", a.pixmap) ||
        !resolve(lib, "_ZN9CAM_UI_VF9getImageREv", a.image) ||
        !resolve(lib, "_ZTV15CAM_UI_PixmapVF", a.pixmapTable) ||
        !resolve(lib, "_ZTV16CAM_UI_OverlayVF", a.overlayTable))
        return false;
    if (reinterpret_cast<unsigned long>(a.construct) - reinterpret_cast<unsigned long>(clientTable) !=
            0x41e04e64UL - 0x41e177d0UL ||
        reinterpret_cast<unsigned long>(a.grab) - reinterpret_cast<unsigned long>(a.pixmapTable) !=
            0x42ab4ea0UL - 0x42ac0c80UL ||
        reinterpret_cast<unsigned long>(a.init) - reinterpret_cast<unsigned long>(a.create) !=
            0x414d14d8UL - 0x414d17f4UL)
        return false;
    api_ = new Api(a);
    return true;
}
bool CameraCover::prepareFrame() {
    if (!frame_.isNull())
        return true;
    int depth = QPixmap::defaultDepth();
    if (depth != 24 && depth != 16)
        return false;
    frame_ = QPixmap(Width, Height);
    if (frame_.isNull())
        return false;
    frame_.fill(Qt::black);
    return true;
}
bool CameraCover::createSurface() {
    if (!prepareFrame())
        return false;
    int depth = frame_.depth();
    std::memset(share_, 0, sizeof(share_));
    api_->init(share_, QString("camera_exdisplay"));
    constructed_ = true;
    if (api_->exists(share_) || !api_->create(share_, Width, Height, depth))
        return false;
    created_ = true;
    api_->attach(share_, shared_);
    return shared_.width() == Width && shared_.height() == Height && shared_.depth() == depth &&
           shared_.bytesPerLine() == frame_.bytesPerLine();
}
bool CameraCover::open() {
    if (active())
        return true;
    panel_.release();
    failure_ = 0;
    cliState_ = "surface";
    checkedIndicators_ = indicators_ = false;
    if (!api_ || !createSurface()) {
        close();
        return fail("Экран занят");
    }
    cliState_ = "connect";
    void *p = std::calloc(1, 52);
    if (!p) {
        close();
        return fail("Нет связи с экраном");
    }
    api_->construct(p, 0, "telemotomax-circle");
    client_ = static_cast<QObject *>(p);
    if (!connect(client_, SIGNAL(sessionBegan()), this, SLOT(sessionReady())) ||
        !connect(client_, SIGNAL(getMessage(int,int)), this, SLOT(message(int,int)))) {
        close();
        return fail("Нет связи с экраном");
    }
    session_.start();
    lastPress_ = -700;
    lastSend_ = -500;
    lastAck_ = 0;
    missingModelSince_ = -1;
    std::fprintf(stderr, "Camera: opening CLI session\n");
    api_->begin(client_);
    return true;
}
bool CameraCover::active() const {
    return client_ != 0;
}
void CameraCover::close() {
    panel_.release();
    panelTime_ = QTime();
    freshFrame_ = false;
    panelFailed_ = false;
    if (client_) {
        disconnect(client_, 0, this, 0);
        if (ready_)
            send(Quit, 0);
        api_->end(client_);
        api_->destruct(client_);
        std::free(client_);
        client_ = 0;
    }
    ready_ = waiting_ = shown_ = lost_ = pending_ = starting_ = sentFrame_ = false;
    configured_ = false;
    controlsSecond_ = -2;
    if (created_) {
        api_->detach(share_);
        api_->destroy(share_);
        created_ = false;
    }
    if (constructed_) {
        api_->deinit(share_);
        constructed_ = false;
    }
    shared_ = QPixmap();
    frame_ = QPixmap();
    rows_ = QByteArray();
}
void CameraCover::sessionReady() {
    if (lost_ || ready_)
        return;
    cliState_ = "ready";
    std::fprintf(stderr, "Camera: CLI session ready\n");
    ready_ = true;
    shown_ = waiting_ = pending_ = sentFrame_ = false;
    configured_ = false;
    controlsSecond_ = -2;
    lastSend_ = -500;
}
void CameraCover::message(int code, int) {
    if (!ready_)
        return;
    if (code == Painted && waiting_) {
        waiting_ = false;
        configured_ = true;
        if (sentFrame_) {
            if (!shown_)
                std::fprintf(stderr, "Camera: first CLI frame acknowledged\n");
            cliState_ = "ok";
            shown_ = true;
            lastAck_ = session_.elapsed();
        }
    } else if (code == Shutter)
        press();
    else if (code == Closed) {
        // The shell can dismiss the outer window just ahead of the lid-open
        // event. Disarm immediately and give Platform time to switch screens.
        pending_ = false;
        ready_ = false;
        lost_ = true;
        cliState_ = "closed";
        lastAck_ = session_.elapsed();
    }
}
void CameraCover::press() {
    if (!active() || lost_ || stopping_ || starting_)
        return;
    const int now = session_.elapsed();
    // Require a visible preview to start. A recorder already running must
    // still accept Stop if the camera withdraws its preview buffer.
    if (now - lastPress_ >= 700 &&
        (recording_ || (shown_ && now - lastAck_ < 1200)))
        pending_ = true;
}
bool CameraCover::takeShutter() {
    if (!pending_ || !active() || lost_)
        return false;
    pending_ = false;
    lastPress_ = session_.elapsed();
    stopping_ = recording_;
    starting_ = !recording_;
    return true;
}
void CameraCover::send(int code, int value) {
    api_->send(client_, code, value);
}
QString CameraCover::status() const {
    QString details;
    details.sprintf("%s %x %dx%d  fb2=%s/%d  CLI=%s", source_, format_, width_, height_,
                    panel_.stage(), panel_.error(), cliState_);
    if (checkedIndicators_)
        details += indicators_ ? " icons=1" : " icons=0";
    if (previewWidth_ && (previewWidth_ != width_ || previewHeight_ != height_)) {
        QString before;
        before.sprintf("  prev=%dx%d", previewWidth_, previewHeight_);
        details += before;
    }
    if (misses_ || retries_) {
        QString counts;
        counts.sprintf("  skip=%d retry=%d", misses_, retries_);
        details += counts;
    }
    return QString::fromUtf8("Камера V8  ") + details;
}
QString CameraCover::failure() const {
    return uiText(failure_ ? failure_ : "Нет видоискателя");
}
bool CameraCover::fail(const char *reason) {
    failure_ = reason;
    pending_ = false;
    std::fprintf(stderr, "Camera: %s  %s\n", reason, status().utf8().data());
    return false;
}
bool CameraCover::tick(void *model, bool recording) {
    if (!model) {
        // Losing sight of GlobalModel for a tick is not a recorder stop.
        // Do not restart the counter or dispatch a key to an unknown view.
        recording = recording_;
        if (!recording_)
            pending_ = false;
    }
    if (recording != recording_)
        pending_ = false;
    if (recording && !recording_) {
        previewWidth_ = width_;
        previewHeight_ = height_;
        elapsed_.start();
    }
    recording_ = recording;
    if (recording)
        starting_ = false;
    if (!active()) {
        // openwindow does not paint the camera while the lid is open.
        // A failed secondary output must not stop the normal video dialog.
        if (!api_ || panelFailed_ || (!panelTime_.isNull() && panelTime_.elapsed() < 180))
            return true;
        panelTime_.start();
        if (!prepareFrame()) {
            panelFailed_ = true;
            return true;
        }
    }
    const bool closed = active();
    int now = closed ? session_.elapsed() : 0;
    if (model)
        missingModelSince_ = -1;
    if (closed && recording && pending_ && model && !lost_)
        return true; // Dispatch Stop before reading or retrying an LCD frame.
    if (closed && starting_ && now - lastPress_ > 5000)
        return fail("Запись не началась");
    if (closed && now - lastAck_ > (lost_ ? 500 : 5000)) {
        // The firmware briefly withdraws GlobalModel during transitions.
        // Allow it to return so a known recording can be finalized safely.
        if (recording && !model) {
            if (missingModelSince_ < 0)
                missingModelSince_ = now;
            if (now - missingModelSince_ < 1200)
                return true;
        }
        if (lost_)
            return fail("Экран закрыт системой");
        if (!ready_)
            return fail("Нет связи с экраном");
        return fail(sentFrame_ ? "Экран не подтвердил кадр" : "Нет кадра камеры");
    }
    if (closed && (!ready_ || lost_))
        return true;
    if (closed && waiting_) {
        // openwindow may still be copying the last frame. Retry the message
        // without ever modifying that surface before Painted.
        if (now - lastSend_ >= 500) {
            ++retries_;
            lastSend_ = now;
            send(Frame, 0);
        }
        return true;
    }
    // A new camera image can be presented on the next poll after Painted.
    // Fall back to the usual poll interval if the VF has stopped notifying.
    if (closed && recording && !freshFrame_ && shown_ && !pending_ && !panelTime_.isNull() &&
        panelTime_.elapsed() < 180 && now - lastAck_ < 700 &&
        controlsSecond_ == elapsed_.elapsed() / 1000)
        return true;
    if (closed)
        panelTime_.start();
    freshFrame_ = false;
    bool copied = copyFrame(model);
    if (copied)
        lastFrame_.start();
    else if (sentFrame_) {
        // The recorder can briefly withdraw the VF while switching buffers.
        // Keep the previous picture and its real ACK, never extend its lifetime.
        ++misses_;
        if (!recording)
            pending_ = false;
        if (lastFrame_.elapsed() < 1200)
            return true;
    }
    bool controlsChanged = drawControls(copied);
    if (!closed) {
        if (copied || controlsChanged)
            panelFailed_ = !panel_.present(frame_, controlsChanged);
        sentFrame_ = copied;
        return true;
    }
    if (shown_ && !checkedIndicators_) {
        checkedIndicators_ = true;
        indicators_ = CameraPanel::copyIndicators(shared_, frame_);
        controlsChanged = controlsChanged || indicators_;
        std::fprintf(stderr, "Camera: CLI icons=%d\n", int(indicators_));
    }
    if (!copied) {
        shown_ = false;
        if (!recording)
            pending_ = false;
        cliState_ = "waiting";
    } else if (!shown_)
        cliState_ = "sent";
    // Keep a stationary live preview acknowledged for the side key. A
    // waiting image requires no further updates once acknowledged.
    if (!updateSurface(controlsChanged) && (!copied || now - lastAck_ < 700))
        return true;
    if (!configured_) {
        send(Overlay, 0); // Ask openwindow to read camera_exdisplay.
        send(SelfTimer, 0);
        send(Metadata, 0);
        // Zero tells the shell to show a storage-full dialog on a key
        // press. Gate recording locally on a real frame acknowledgement.
        send(Remaining, 1);
    }
    lastSend_ = now;
    sentFrame_ = copied;
    waiting_ = true;
    send(Frame, 0);
    return true;
}

bool CameraCover::updateSurface(bool controlsChanged) {
    // Never paint on a shared QPixmap (Qt may detach it). The shell reads
    // this surface asynchronously. Leave the static labels untouched.
    const int pixel = frame_.depth() / 8;
    bool changed = false;
    for (int y = 0; y < Height; ++y) {
        bool picture = y >= Top && y < Top + Side;
        if (!picture && !controlsChanged && configured_)
            continue;
        int offset = picture && configured_ ? Left * pixel : 0;
        int count = offset ? Side * pixel : frame_.bytesPerLine();
        const unsigned char *src = frame_.scanLine(y) + offset;
        unsigned char *dst = shared_.scanLine(y) + offset;
        if (!configured_ || std::memcmp(dst, src, count)) {
            std::memcpy(dst, src, count);
            changed = true;
        }
    }
    return changed;
}

namespace {
// An enlarged preview can repeat a source scanline. Reuse its rendered pixels,
// including any RGB/YUV conversion, without touching captions or side margins.
bool repeatRow(const CameraCrop &crop, QPixmap &frame, int y, int bytes) {
    if (!y || crop.outputRow[y] != crop.outputRow[y - 1])
        return false;
    std::memcpy(frame.scanLine(Top + y) + Left * bytes,
                frame.scanLine(Top + y - 1) + Left * bytes, Side * bytes);
    return true;
}
} // namespace

// grabBufferR holds the native viewfinder lock. Keep it only for the
// source reads, never through scaling, colour conversion or LCD work.
struct CameraCover::FrameRead {
    Api *api;
    void *vf;
    FrameRead(Api *a, void *view) : api(a), vf(view) { api->grab(vf); }
    ~FrameRead() { unlock(); }
    void unlock() {
        if (vf) {
            api->release(vf);
            vf = 0;
        }
    }
};
unsigned char *CameraCover::reserveRows(int stride) {
    unsigned bytes = crop_.rows * stride;
    if (rows_.size() < bytes && !rows_.resize(bytes))
        return 0;
    return reinterpret_cast<unsigned char *>(rows_.data());
}
bool CameraCover::copyPixmap(FrameRead &read) {
    // PixmapVF keeps a full LCD pixmap. setDisplayRange changes the
    // CAM_Image origin and size in that pixmap, including at record start.
    // Fetch both from the same locked slot and exclude stale border pixels.
    const QPixmap *source = api_->pixmap(read.vf);
    const void *image = api_->image(read.vf);
    if (!source || !dimensions(source->width(), source->height()) ||
        source->depth() != frame_.depth() || !image || !field<unsigned char>(image, 12))
        return false;
    width_ = field<int>(image, 0x28);
    height_ = field<int>(image, 0x2c);
    format_ = field<int>(image, 0x30);
    const int bytes = frame_.depth() / 8, pitch = source->bytesPerLine();
    if (!dimensions(width_, height_) || width_ > source->width() || height_ > source->height() ||
        (bytes == 3 ? (format_ != 0x6b && format_ != 0x6c) : format_ != 0x66) ||
        pitch < source->width() * bytes || pitch > 2048 || field<int>(image, 0x44) != pitch)
        return false;
    const unsigned char *base = source->scanLine(0);
    const unsigned char *data = field<const unsigned char *>(image, 0x54);
    const int rowBytes = width_ * bytes;
    const unsigned long start = reinterpret_cast<unsigned long>(base);
    const unsigned long origin = reinterpret_cast<unsigned long>(data);
    if (!base || !data || origin < start)
        return false;
    const unsigned long offset = origin - start, columnBytes = offset % pitch;
    // dataLen includes a full pitch for the last row even if x is nonzero.
    // Validate the actual last pixel against both the range and its backing.
    if (offset / pitch > unsigned(source->height() - height_) || columnBytes % bytes ||
        columnBytes > unsigned(source->width() * bytes - rowBytes) ||
        field<int>(image, 0x58) < (height_ - 1) * pitch + rowBytes)
        return false;
    crop_.set(width_, height_, active());
    const int stride = crop_.span * bytes;
    unsigned char *rows = reserveRows(stride);
    if (!rows)
        return false;
    crop_.snapshot(data + crop_.left * bytes, pitch, stride, rows, stride);
    read.unlock();
    for (int y = 0; y < Side; ++y) {
        if (repeatRow(crop_, frame_, y, bytes))
            continue;
        const unsigned char *row = rows + crop_.outputRow[y] * stride;
        unsigned char *out = frame_.scanLine(Top + y) + Left * bytes;
        for (int x = 0; x < Side; ++x) {
            const unsigned char *pixel = row + bytes * crop_.x[x];
            *out++ = pixel[0];
            *out++ = pixel[1];
            if (bytes == 3)
                *out++ = pixel[2];
        }
    }
    return true;
}
namespace {
struct Plane {
    const unsigned char *data;
    int length, stride, width, height;
    bool valid(int w, int h) const {
        return data && width == w && height == h && stride >= w && stride <= 2048 &&
               length >= (h - 1) * stride + w;
    }
};
inline int clip(int value) {
    return value < 0 ? 0 : value > 255 ? 255 : value;
}
} // namespace

bool CameraCover::copyImage(void *image, FrameRead *read) {
    if (!image || !field<unsigned char>(image, 12))
        return false;
    int w = width_ = field<int>(image, 0x28), h = height_ = field<int>(image, 0x2c);
    format_ = field<int>(image, 0x30);
    if (!dimensions(w, h))
        return false;
    crop_.set(w, h, active());
    const bool rgb18 = frame_.depth() == 24;
    // For the RGB LCD layer, OverlayVF::initVFBufferImage selects 0x6b
    // internally, but passes 0x6a to setImage. The origin includes the
    // viewfinder offset and rows retain the full LCD pitch.
    if (format_ == 0x6a) {
        int stride = field<int>(image, 0x44);
        int length = field<int>(image, 0x58);
        const unsigned char *data = field<const unsigned char *>(image, 0x54);
        if (!data || stride < w * 3 || stride > 2048 || length < (h - 1) * stride + w * 3)
            return false;
        const int rowBytes = crop_.span * 3;
        unsigned char *rows = reserveRows(rowBytes);
        if (!rows)
            return false;
        crop_.snapshot(data + crop_.left * 3, stride, rowBytes, rows, rowBytes);
        if (read)
            read->unlock();
        for (int y = 0; y < Side; ++y) {
            if (repeatRow(crop_, frame_, y, rgb18 ? 3 : 2))
                continue;
            const unsigned char *row = rows + crop_.outputRow[y] * rowBytes;
            unsigned char *out = frame_.scanLine(Top + y) + Left * (rgb18 ? 3 : 2);
            for (int x = 0; x < Side; ++x) {
                const unsigned char *pixel = row + crop_.x[x] * 3;
                if (rgb18) {
                    *out++ = pixel[0];
                    *out++ = pixel[1];
                    *out++ = pixel[2] | 0xfc;
                } else {
                    unsigned rgb = pixel[0] | (pixel[1] << 8) | (pixel[2] << 16);
                    unsigned rgb565 = ((rgb >> 2) & 0xf800) | ((rgb >> 1) & 0x7ff);
                    *out++ = rgb565;
                    *out++ = rgb565 >> 8;
                }
            }
        }
        return true;
    }
    // OverlayVF::setYUV422Image uses three separate, pitched planes.
    if (format_ != 0xce || (w & 1))
        return false;
    Plane planes[3];
    for (int i = 0; i < 3; ++i) {
        void *p = field<void *>(image, 0xbc + i * 4);
        if (!p)
            return false;
        planes[i] = field<Plane>(p, 0);
        if (!planes[i].valid(i ? w / 2 : w, h))
            return false;
    }
    // Chroma pairs are relative to the original image, even when the
    // first luma pixel of the crop is the second pixel of its pair.
    const int chroma = crop_.chromaWidth(), phase = crop_.left & 1;
    const int pitch = crop_.span + 2 * chroma;
    unsigned char *rows = reserveRows(pitch);
    if (!rows)
        return false;
    crop_.snapshot(planes[0].data + crop_.left, planes[0].stride, crop_.span, rows, pitch);
    for (int p = 1; p < 3; ++p)
        crop_.snapshot(planes[p].data + crop_.left / 2, planes[p].stride, chroma,
                       rows + crop_.span + (p - 1) * chroma, pitch);
    if (read)
        read->unlock();
    for (int y = 0; y < Side; ++y) {
        if (repeatRow(crop_, frame_, y, rgb18 ? 3 : 2))
            continue;
        const unsigned char *line = rows + crop_.outputRow[y] * pitch;
        const unsigned char *row[3] = {line, line + crop_.span, line + crop_.span + chroma};
        unsigned char *out = frame_.scanLine(Top + y) + Left * (rgb18 ? 3 : 2);
        for (int x = 0; x < Side; ++x) {
            int sx = crop_.x[x];
            int luma = 298 * (row[0][sx] - 16) + 128;
            const int pair = (sx + phase) / 2;
            int u = row[1][pair] - 128, v = row[2][pair] - 128;
            int red = clip((luma + 409 * v) >> 8);
            int green = clip((luma - 100 * u - 208 * v) >> 8);
            int blue = clip((luma + 516 * u) >> 8);
            // Motorola QWS packs its 24-bit pixmaps as A6:R6:G6:B6.
            unsigned pixel = rgb18 ? 0xfc0000 | ((red >> 2) << 12) | ((green >> 2) << 6) | (blue >> 2)
                                   : ((red >> 3) << 11) | ((green >> 2) << 5) | (blue >> 3);
            *out++ = pixel;
            *out++ = pixel >> 8;
            if (rgb18)
                *out++ = pixel >> 16;
        }
    }
    return true;
}
bool CameraCover::copyFrame(void *model) {
    // Only read the active previewer that the camera manager passed to
    // CAM_Engine. Never replace a previewer or touch the 3GP recorder.
    void *vf = model ? field<void *>(model, 0x204) : 0;
    width_ = height_ = format_ = 0;
    if (!vf) {
        source_ = model ? "no-vf" : "no-model";
        return false;
    }
    // The video view uses the previewer cached by GlobalModel at +0x1ac.
    // During camera start/teardown +0x204 can still refer to an old view.
    if (vf != field<void *>(model, 0x1ac) || (reinterpret_cast<unsigned long>(vf) & 3)) {
        source_ = "switch-vf";
        return false;
    }
    void **table = field<void **>(vf, 0);
    bool pixmap = table == api_->pixmapTable + 2;
    if (!pixmap && table != api_->overlayTable + 2) {
        source_ = "unknown-vf";
        return false;
    }
    source_ = pixmap ? "pixmap" : "overlay";
    // grabBufferR() assumes the writer has already published a valid slot.
    unsigned begin = field<unsigned>(vf, 0x58), end = field<unsigned>(vf, 0x5c);
    unsigned index = field<unsigned>(vf, 0x68);
    if (!begin || ((begin | end) & 3) || end <= begin || end - begin > 8 * sizeof(void *) ||
        index >= (end - begin) / sizeof(void *) ||
        !field<void *>(reinterpret_cast<void *>(begin), index * 4))
        return false;
    FrameRead read(api_, vf);
    bool ok = pixmap ? copyPixmap(read) : copyImage(api_->image(vf), &read);
    if (!ok)
        source_ = pixmap ? "bad-pixmap" : "bad-image";
    return ok;
}
bool CameraCover::drawControls(bool hasFrame) {
    int secs = recording_ ? elapsed_.elapsed() / 1000 : -1;
    if (secs > limit_)
        secs = limit_;
    if (secs == controlsSecond_ && hasFrame == sentFrame_)
        return false;
    controlsSecond_ = secs;
    QPainter p(&frame_);
    QFont font = p.font();
    font.setPixelSize(18);
    font.setBold(true);
    p.setFont(font);
    const int header = active() ? CameraPanel::IndicatorHeight : 0;
    const int label = active() ? header : 14;
    // On a fresh fold the same pixmap can still contain open-lid text.
    int keep = active() && indicators_ ? header : 0;
    p.fillRect(0, keep, Width, Top - keep, Qt::black);
    p.fillRect(0, Top + Side, Width, Top, Qt::black);
    p.setPen(Qt::white);
    if (!hasFrame) {
        p.fillRect(Left, Top, Side, Side, QColor(32, 39, 54));
        p.drawText(Left, Top, Side, Side, Qt::AlignCenter, uiText("Жду кадр…"));
    }
    if (recording_) {
        QString timer;
        timer.sprintf("0:%02d / 0:%02d", secs, limit_);
        p.drawText(12, label, Width - 12, Top - label, Qt::AlignCenter, timer);
        p.setPen(Qt::NoPen);
        p.setBrush(QColor(242, 58, 68));
        p.drawEllipse(41, (label + Top - 13) / 2, 13, 13);
        p.fillRect(Left, Top + Side, Side * secs / limit_, 3, QColor(242, 58, 68));
    } else
        p.drawText(0, label, Width, Top - label, Qt::AlignCenter, uiText("Кружок"));
    p.setPen(Qt::white);
    font.setPixelSize(16);
    p.setFont(font);
    if (hasFrame)
        p.drawText(0, Top + Side + 4, Width, 32, Qt::AlignCenter,
                   uiText(recording_ ? (active() ? "Боковая • Стоп" : "Центр • Стоп")
                                     : (active() ? "Боковая • Старт" : "Центр • Старт")));
    return true;
}
} // namespace tmm
