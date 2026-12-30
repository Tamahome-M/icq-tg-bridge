#include "capture.h"
#include "capture_codec.h"
#include "capture_media.h"
#include "camera_ui_v8.h"
#include <qdialog.h>
#include <qarray.h>
#include <qimage.h>
#include <qfileinfo.h>
#include <ezxsound.h>
#include <pthread.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <fcntl.h>
#include <dlfcn.h>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
namespace tmm {
namespace {
template <class T> T fn(void *p) {
    T f;
    std::memcpy(&f, &p, sizeof(f));
    return f;
}
unsigned long now() {
    timeval value;
    gettimeofday(&value, 0);
    return static_cast<unsigned long>(value.tv_sec) * 1000 + value.tv_usec / 1000;
}
bool reserve(const QString &path) {
    int fd = ::open(path.local8Bit().data(), O_WRONLY | O_CREAT | O_EXCL, 0600);
    if (fd < 0)
        return false;
    ::close(fd);
    return true;
}
bool copyFile(const QString &from, const QString &to) {
    if (from == to)
        return QFileInfo(to).size() > 0;
    FILE *in = std::fopen(from.local8Bit().data(), "rb");
    if (!in)
        return false;
    FILE *out = std::fopen(to.local8Bit().data(), "wb");
    if (!out) {
        std::fclose(in);
        return false;
    }
    char buffer[8192];
    size_t n;
    unsigned total = 0;
    bool ok = true;
    while ((n = std::fread(buffer, 1, sizeof(buffer), in)) != 0) {
        total += n;
        if (total > 16 * 1024 * 1024 || std::fwrite(buffer, 1, n, out) != n) {
            ok = false;
            break;
        }
    }
    if (std::ferror(in) || std::ferror(out))
        ok = false;
    if (std::fclose(out))
        ok = false;
    std::fclose(in);
    return ok && total > 0;
}
} // namespace
// Use the stock VoiceNote input device (0x303) and 160-sample AMR frames.
// Keep the native 4000-sample packet size. Only the worker touches the AAL
// handle: pause/close share AAL_read's mutex and cannot safely cancel it from UI.
class VoiceCapture {
  public:
    VoiceCapture(const char *path, int seconds, unsigned bitrate)
        : path_(path), seconds_(seconds), bitrate_(bitrate), started_(false), stop_(false),
          done_(false), error_(0), frames_(0) {
        pthread_mutex_init(&mutex_, 0);
    }
    ~VoiceCapture() {
        stop();
        if (started_)
            pthread_join(thread_, 0);
        pthread_mutex_destroy(&mutex_);
    }
    bool start() {
        started_ = pthread_create(&thread_, 0, entry, this) == 0;
        return started_;
    }
    void stop() {
        pthread_mutex_lock(&mutex_);
        stop_ = true;
        pthread_mutex_unlock(&mutex_);
    }
    bool done() {
        pthread_mutex_lock(&mutex_);
        bool value = done_;
        pthread_mutex_unlock(&mutex_);
        return value;
    }
    unsigned error() const {
        return error_;
    }
    unsigned frames() {
        pthread_mutex_lock(&mutex_);
        unsigned value = frames_;
        pthread_mutex_unlock(&mutex_);
        return value;
    }

  private:
    bool stopped() {
        pthread_mutex_lock(&mutex_);
        bool value = stop_;
        pthread_mutex_unlock(&mutex_);
        return value;
    }
    static void *entry(void *p) {
        VoiceCapture *self = static_cast<VoiceCapture *>(p);
        self->record();
        pthread_mutex_lock(&self->mutex_);
        self->done_ = true;
        pthread_mutex_unlock(&self->mutex_);
        return 0;
    }
    void record() {
        AmrWriter writer;
        if (!writer.open(path_.c_str(), bitrate_)) {
            error_ = writer.error();
            return;
        }
        if (stopped())
            return;
        AM_NORMAL_DEV_INTERFACE input(static_cast<SOUNDM_AUDIO_NORMALDEV_TYPE_ENUM_T>(0x303));
        const unsigned chunk = 4000; // Stock VoiceNote PCM packet at 8 kHz.
        short samples[chunk], frame[160];
        unsigned filled = 0, deadline = now() + 5000;
        while (!stopped() && frames_ < static_cast<unsigned>(seconds_) * 50) {
            if (input.canRead() != 0) {
                if (static_cast<long>(now() - deadline) >= 0) {
                    error_ = 201;
                    break;
                }
                usleep(20000);
                continue;
            }
            // canRead may wait for the audio service. A Stop received during
            // that wait must not start another blocking PCM read afterward.
            if (stopped())
                break;
            int count = input.read(samples, chunk);
            if (stopped())
                break;
            if (count < 0 || count > static_cast<int>(chunk)) {
                error_ = 202;
                break;
            }
            if (!count) {
                if (static_cast<long>(now() - deadline) >= 0) {
                    error_ = 201;
                    break;
                }
                usleep(20000);
                continue;
            }
            deadline = now() + 5000;
            for (int i = 0;
                 i < count && !stopped() && frames_ < static_cast<unsigned>(seconds_) * 50;) {
                unsigned take = 160 - filled;
                if (take > static_cast<unsigned>(count - i))
                    take = count - i;
                std::memcpy(frame + filled, samples + i, take * sizeof(short));
                filled += take;
                i += take;
                if (filled == 160) {
                    if (!writer.write(frame)) {
                        error_ = writer.error();
                        break;
                    }
                    filled = 0;
                    pthread_mutex_lock(&mutex_);
                    ++frames_;
                    pthread_mutex_unlock(&mutex_);
                }
            }
            if (error_)
                break;
        }
        input.close();
        if (!writer.close() && !error_)
            error_ = writer.error();
    }
    std::string path_;
    int seconds_;
    unsigned bitrate_;
    pthread_t thread_;
    pthread_mutex_t mutex_;
    bool started_, stop_, done_;
    unsigned error_, frames_;
};
CaptureController::CaptureController(QObject *p)
    : QObject(p), window_(0), dialog_(0), videoUi_(0), coverFailed_(false), originalOrientation_(false),
      waitingForLease_(false), pendingCompact_(false), pendingClosed_(false), busy_(false),
      cancelled_(false), cameraLibrary_(0),
      cameraEngineLibrary_(0), globalModel_(0), recorderVtable_(0), setVideoLength_(0),
      voice_(0), size_("480x640"), encoding_("jpeg"), voiceBitrate_(6700),
      duration_(0), videoSeconds_(0) {
    connect(&timer_, SIGNAL(timeout()), this, SLOT(poll()));
}
CaptureController::~CaptureController() {
    if (waitingForLease_)
        discardPendingCamera();
    cancel();
    timer_.stop();
    delete voice_;
    voice_ = 0;
    if (busy_ && !destination_.isEmpty())
        unlink(destination_.local8Bit().data());
}
void CaptureController::setWindow(QWidget *w) {
    window_ = w;
}
QStringList CaptureController::supportedSizes() {
    return QStringList::split('|', "960x1280|480x640|640x480|320x240|240x320|160x120");
}
QStringList CaptureController::supportedEncodings() {
    return QStringList::split('|', "jpeg");
}
void CaptureController::setProfile(const QString &size, const QString &encoding) {
    if (supportedSizes().contains(size) && encoding.lower() == "jpeg") {
        size_ = size;
        encoding_ = "jpeg";
    }
}
void CaptureController::setVoiceBitrate(unsigned bitrate) {
    // The client presents 4.8/5.2/8.0 kbit/s, whereas native AMR expects
    // the exact 4750/5150/7950 bit/s modes.
    if (bitrate == 4800)
        bitrate = 4750;
    else if (bitrate == 5200)
        bitrate = 5150;
    else if (bitrate == 8000)
        bitrate = 7950;
    const unsigned rates[] = {4750, 5150, 5900, 6700, 7400, 7950, 10200, 12200};
    for (unsigned i = 0; i < 8; ++i)
        if (rates[i] == bitrate)
            voiceBitrate_ = bitrate;
}
bool CaptureController::busy() const {
    return busy_;
}
void CaptureController::fitPhotoSize(int &width, int &height, int maximumWidth, int maximumHeight) {
    if (width <= 0 || height <= 0 || maximumWidth <= 0 || maximumHeight <= 0 ||
        (width <= maximumWidth && height <= maximumHeight))
        return;
    if (static_cast<long>(width) * maximumHeight > static_cast<long>(height) * maximumWidth) {
        height = static_cast<long>(height) * maximumWidth / width;
        width = maximumWidth;
        if (!height)
            height = 1;
    } else {
        width = static_cast<long>(width) * maximumHeight / height;
        height = maximumHeight;
        if (!width)
            width = 1;
    }
}
unsigned CaptureController::durationSeconds() const {
    return voice_ ? voice_->frames() / 50 : duration_;
}
void CaptureController::capturePhoto(const QString &path) {
    camera(path, false, 0);
}
void CaptureController::recordVideo(const QString &path, int seconds, bool useCover, bool compact) {
    coverStatus_ = QString::null;
    originalOrientation_ = false;
    camera(path, true, seconds, useCover, compact);
    if (!waitingForLease_)
        emit videoDialogClosed();
}
bool CaptureController::setCoverClosed(bool closed) {
    if (waitingForLease_) {
        pendingClosed_ = closed;
        return true;
    }
    pendingClosed_ = false;
    if (!videoUi_ || cancelled_)
        return false;
    if (!videoUi_->setCoverClosed(closed)) {
        coverFailed_ = closed;
        return false;
    }
    return true;
}
bool CaptureController::coverActive() const {
    return videoUi_ && videoUi_->coverActive();
}
void CaptureController::recordVoice(const QString &path, int seconds) {
    if (busy_) {
        emit error(QString::fromUtf8("Запись уже идёт"));
        return;
    }
    if (seconds < 1)
        seconds = 1;
    if (seconds > 600)
        seconds = 600;
    if (!reserve(path)) {
        emit error(QString::fromUtf8("Не удалось создать файл записи"));
        return;
    }
    destination_ = path;
    cancelled_ = false;
    duration_ = 0;
    voice_ = new VoiceCapture(path.local8Bit().data(), seconds, voiceBitrate_);
    if (!voice_->start()) {
        delete voice_;
        voice_ = 0;
        unlink(path.local8Bit().data());
        destination_ = QString::null;
        emit error(QString::fromUtf8("Не удалось начать запись"));
        return;
    }
    busy_ = true;
    timer_.start(100);
}
void CaptureController::stop() {
    if (voice_) {
        std::fprintf(stderr, "Voice recording: stop requested at %u AMR frames\n",
                     voice_->frames());
        voice_->stop();
    } else if (dialog_ || waitingForLease_)
        cancel();
}
void CaptureController::discardPendingCamera() {
    timer_.stop();
    waitingForLease_ = pendingClosed_ = false;
    lidLease_.release();
    unlink(destination_.local8Bit().data());
    destination_ = QString::null;
    busy_ = false;
    videoSeconds_ = 0;
}
void CaptureController::cancel() {
    if (!busy_)
        return;
    if (dialog_ && dialog_->result() == QDialog::Accepted)
        return; // A late AM/background notification cannot discard a saved shot.
    cancelled_ = true;
    if (waitingForLease_) {
        discardPendingCamera();
        emit cancelled();
        return;
    }
    if (videoUi_)
        videoUi_->setCoverClosed(false);
    if (voice_)
        voice_->stop();
    if (dialog_) {
        fn<void (*)(void *)>(dlsym(cameraLibrary_, "_ZN10CAM_UI_Dlg6cancelEv"))(dialog_);
    }
}
void CaptureController::poll() {
    if (waitingForLease_) {
        int elapsed = leaseStart_.elapsed();
        if (lidLease_.waiting()) {
            if (elapsed >= 0 && elapsed < 3000)
                return;
            lidLease_.release();
        }
        timer_.stop();
        waitingForLease_ = false;
        openCamera(true, true, pendingCompact_);
        emit videoDialogClosed();
        return;
    }
    if (voice_ && voice_->done()) {
        timer_.stop();
        unsigned code = voice_->error(), frames = voice_->frames();
        std::fprintf(stderr, "Voice recording: completed, %u AMR frames, error %u, cancelled %d\n",
                     frames, code, cancelled_ ? 1 : 0);
        delete voice_;
        voice_ = 0;
        busy_ = false;
        QString path = destination_;
        destination_ = QString::null;
        if (cancelled_ || code || !frames) {
            unlink(path.local8Bit().data());
            if (cancelled_)
                emit cancelled();
            else
                emit error(QString::fromUtf8("Ошибка записи звука: ") + QString::number(code));
        } else {
            duration_ = (frames + 49) / 50;
            emit ready(path, "audio/amr");
        }
        return;
    }
    if (dialog_ && videoSeconds_ && !cancelled_) {
        if (pendingClosed_ && !setCoverClosed(true)) {
            cancel();
            return;
        }
        if (videoUi_ && !videoUi_->pollCover()) {
            coverFailed_ = true;
            cancel();
            return;
        }
        // The side key above can synchronously finalize or cancel a clip.
        if (cancelled_ || !dialog_ || dialog_->result() == QDialog::Accepted)
            return;
        // SAedition camera manager is a second base at +208. Its model owns the
        // stock CAM_3GPRecorder at +416 (same path used by the native Record key).
        void *model = globalModel_(reinterpret_cast<char *>(dialog_) + 208);
        if (!model)
            return;
        void *recorder = 0;
        std::memcpy(&recorder, static_cast<char *>(model) + 416, 4);
        if (!recorder)
            return;
        void **table = 0;
        std::memcpy(&table, recorder, 4);
        if (table != recorderVtable_ + 2)
            return;
        int current = 0;
        std::memcpy(&current, static_cast<char *>(recorder) + 24, 4);
        if (current != videoSeconds_)
            setVideoLength_(recorder, videoSeconds_);
    }
}
void CaptureController::camera(const QString &path, bool video, int seconds, bool useCover,
                               bool compact) {
    if (busy_) {
        emit error(QString::fromUtf8("Камера уже открыта"));
        return;
    }
    if (!cameraLibrary_)
        cameraLibrary_ = dlopen("libezxcamera.so.1", RTLD_NOW | RTLD_GLOBAL);
    if (!cameraEngineLibrary_)
        cameraEngineLibrary_ = dlopen("libezxcameraengine.so.1", RTLD_NOW | RTLD_GLOBAL);
    const char *symbols[] = {"CreateCameraDlg",
                             "DestroyCameraDlg",
                             "SetCameraFileName",
                             "GetCameraFileName",
                             "GetCameraData",
                             "SetCameraPhotoMaxLimitation",
                             "SetCameraVideoMaxLimitation",
                             "_ZN10CAM_UI_Dlg6cancelEv",
                             "_ZN14CAM_UI_Manager11globalModelEv"};
    bool valid = cameraLibrary_ && cameraEngineLibrary_ && sizeof(void *) == 4;
    for (unsigned i = 0; valid && i < sizeof(symbols) / sizeof(symbols[0]); ++i)
        valid = dlsym(cameraLibrary_, symbols[i]) != 0;
    if (valid) {
        void *create = dlsym(cameraLibrary_, "CreateCameraDlg"),
             *cancel = dlsym(cameraLibrary_, "_ZN10CAM_UI_Dlg6cancelEv");
        valid = reinterpret_cast<unsigned long>(create) - reinterpret_cast<unsigned long>(cancel) ==
                0x42e52c18UL - 0x42e51d0cUL;
    }
    if (valid && video) {
        globalModel_ = fn<void *(*)(void *)>(dlsym(cameraLibrary_, "_ZN14CAM_UI_Manager11globalModelEv"));
        recorderVtable_ = static_cast<void **>(dlsym(cameraEngineLibrary_, "_ZTV15CAM_3GPRecorder"));
        setVideoLength_ = fn<int (*)(void *, int)>(
            dlsym(cameraEngineLibrary_, "_ZN15CAM_3GPRecorder18setVideoLengthSecsEi"));
        valid = globalModel_ && recorderVtable_ && setVideoLength_;
    }
    if (!valid) {
        emit error(QString::fromUtf8("Недоступна камера этой прошивки V8"));
        return;
    }
    if (!reserve(path)) {
        emit error(QString::fromUtf8("Не удалось создать файл камеры"));
        return;
    }
    busy_ = true;
    cancelled_ = false;
    destination_ = path;
    duration_ = 0;
    videoSeconds_ = video ? (seconds < 1 ? 1 : seconds > 30 ? 30 : seconds) : 0;
    pendingClosed_ = false;
    if (video && useCover && lidLease_.request() && lidLease_.waiting()) {
        // Wait without blocking the GUI. Keep the destination busy across
        // this interval, including any lid, cancel or shutdown event.
        pendingCompact_ = compact;
        waitingForLease_ = true;
        leaseStart_.start();
        timer_.start(25);
        return;
    }
    openCamera(video, useCover, compact);
}
void CaptureController::openCamera(bool video, bool useCover, bool compact) {
    const QString path = destination_;
    if (video && useCover)
        std::fprintf(stderr, "Camera: lid CPU profile before opening: %s\n",
                     lidLease_.held() ? "watcher acknowledged" : "no acknowledgement");
    typedef QDialog *(*Create)(int, int, QWidget *, const char *, bool, bool, const char *);
    dialog_ = fn<Create>(dlsym(cameraLibrary_, "CreateCameraDlg"))(
        video ? 2 : 1, 4 * 1024 * 1024, window_, "telemotomax-camera", true, false, 0);
    if (!dialog_) {
        lidLease_.release();
        busy_ = false;
        unlink(path.local8Bit().data());
        destination_ = QString::null;
        emit error(QString::fromUtf8("Не удалось открыть камеру"));
        return;
    }
    fn<void (*)(void *, const char *)>(dlsym(cameraLibrary_, "SetCameraFileName"))(
        dialog_, path.local8Bit().data());
    int x = size_.find('x'), width = size_.left(x).toInt(), height = size_.mid(x + 1).toInt();
    CameraUiV8 cameraUi(dialog_, cameraLibrary_, video);
    if (!cameraUi.valid() || (video && !cameraUi.setVideoSize(cameraLibrary_, compact))) {
        cameraUi.detach();
        fn<void (*)(void *)>(dlsym(cameraLibrary_, "DestroyCameraDlg"))(dialog_);
        lidLease_.release();
        dialog_ = 0;
        busy_ = false;
        videoSeconds_ = 0;
        destination_ = QString::null;
        unlink(path.local8Bit().data());
        emit error(QString::fromUtf8("Несовместимый интерфейс камеры V8"));
        return;
    }
    if (video)
        timer_.start(100);
    else
        fn<void (*)(void *, int, int)>(dlsym(cameraLibrary_, "SetCameraPhotoMaxLimitation"))(
            dialog_, width, height);
    coverFailed_ = false;
    if (video && useCover) {
        videoUi_ = &cameraUi;
        if (!cameraUi.enableCover(cameraLibrary_, videoSeconds_))
            std::fprintf(stderr, "Camera: external preview unavailable, using stock controls\n");
    }
    std::fprintf(stderr, "Camera %s: entering native dialog\n", video ? "video" : "photo");
    int result = dialog_->exec();
    const bool rotate = cameraUi.startedClosed();
    QString coverError;
    if (videoUi_) {
        coverStatus_ = cameraUi.coverStatus();
        std::fprintf(stderr, "%s\n", coverStatus_.utf8().data());
        if (coverFailed_)
            coverError = cameraUi.coverFailure();
    }
    videoUi_ = 0;
    std::fprintf(stderr, "Camera %s: native dialog returned %d, cancelled %d\n",
                 video ? "video" : "photo", result, cancelled_ ? 1 : 0);
    cameraUi.detach();
    timer_.stop();
    // Mode 1 returns photo bytes; mode 2 also exposes the recorded video as
    // data. The result belongs to the dialog, not necessarily to a filename.
    // Persist it before DestroyCameraDlg releases its QByteArray/temp file.
    const QString staged = path + ".captured";
    bool ownsStaged = result == QDialog::Accepted && !cancelled_ && reserve(staged);
    CameraVideoInfo info;
    bool ok = ownsStaged && saveCameraResult(dialog_, staged, video ? &info : 0, rotate);
    std::fprintf(stderr, "Camera %s: result saved %d, closing native dialog\n",
                 video ? "video" : "photo", ok ? 1 : 0);
    QDialog *completed = dialog_;
    dialog_ = 0;
    fn<void (*)(void *)>(dlsym(cameraLibrary_, "DestroyCameraDlg"))(completed);
    lidLease_.release();
    std::fprintf(stderr, "Camera %s: native dialog destroyed\n", video ? "video" : "photo");
    videoSeconds_ = 0;
    if (ok && video) {
        const unsigned w = info.width, h = info.height;
        originalOrientation_ = rotate && !info.orientationKnown;
        QString stamp;
        stamp.sprintf("3GP %ux%u  rot=%s", w, h, rotate ? (info.orientationKnown ? "180" : "original") : "0");
        if (w != (compact ? 320u : 352u) || h != (compact ? 240u : 288u))
            stamp += compact ? "  req=320x240" : "  req=352x288";
        if (coverStatus_.isEmpty())
            coverStatus_ = QString::fromUtf8("Камера V8");
        coverStatus_ += "  " + stamp;
    }
    if (ok)
        ok = ::rename(staged.local8Bit().data(), path.local8Bit().data()) == 0;
    if (ownsStaged)
        unlink(staged.local8Bit().data());
    if (ok && !video) {
        QImage image(path);
        ok = !image.isNull();
        if (ok) {
            // Native camera can return a smaller or differently oriented frame.
            // Treat the selected size as bounds, preserving its proportions.
            int fittedWidth = image.width(), fittedHeight = image.height();
            fitPhotoSize(fittedWidth, fittedHeight, width, height);
            if (image.width() != fittedWidth || image.height() != fittedHeight) {
                image = image.smoothScale(fittedWidth, fittedHeight);
                ok = !image.isNull() && image.save(path, "JPEG", 85);
            }
        }
    }
    busy_ = false;
    destination_ = QString::null;
    if (!ok) {
        unlink(path.local8Bit().data());
        if (coverFailed_)
            emit error(coverError);
        else if (!cancelled_ && result == QDialog::Accepted)
            emit error(QString::fromUtf8("Камера не сохранила файл"));
        else
            emit cancelled();
    } else {
        chmod(path.local8Bit().data(), 0600);
        duration_ = video ? captureDuration(path.local8Bit().data()) : 0;
        emit ready(path, video ? "video/3gpp" : "image/jpeg");
    }
}
QString CaptureController::cameraFileName(QDialog *dialog) const {
    // V8 GetCameraFileName returns the model's QString by reference, not a
    // char buffer: its export returns model+584, which CAM_UI_Dlg::done passes
    // directly to QString's copy constructor. Copy while the dialog still owns
    // the model; interpreting these object bytes as UTF-8 corrupts the path.
    const QString *actual =
        fn<const QString *(*)(void *)>(dlsym(cameraLibrary_, "GetCameraFileName"))(dialog);
    return actual ? *actual : QString::null;
}
bool CaptureController::saveCameraResult(QDialog *dialog, const QString &destination,
                                        CameraVideoInfo *video, bool rotate) const {
    // GetCameraData -> CAM_UI_Dlg::data returns const QByteArray& (dialog+384),
    // not a char buffer or a by-value QByteArray with a hidden return argument.
    const QByteArray *data =
        fn<const QByteArray *(*)(void *)>(dlsym(cameraLibrary_, "GetCameraData"))(dialog);
    if (data && data->size()) {
        const unsigned size = data->size();
        std::fprintf(stderr, "Camera result: %u bytes from native buffer\n", size);
        if (size > 4 * 1024 * 1024)
            return false;
        if (video) {
            FILE *source = fmemopen(data->data(), size, "rb");
            if (source) {
                bool ok = saveCameraVideo(source, size, destination.local8Bit().data(), rotate, *video);
                std::fclose(source);
                if (ok)
                    return true;
            }
            // The immutable camera result is still available for a plain save.
            video->orientationKnown = false;
        }
        FILE *out = std::fopen(destination.local8Bit().data(), "wb");
        if (!out)
            return false;
        bool ok = std::fwrite(data->data(), 1, size, out) == size && !std::ferror(out);
        if (std::fclose(out))
            ok = false;
        return ok;
    }
    const QString recorded = cameraFileName(dialog);
    std::fprintf(stderr, "Camera result: empty native buffer, filename %s\n",
                 recorded.isEmpty() ? "empty" : "present");
    if (recorded.isEmpty())
        return false;
    if (video) {
        FILE *source = std::fopen(recorded.local8Bit().data(), "rb");
        if (!source)
            return false;
        struct stat st;
        bool ok = !fstat(fileno(source), &st) && S_ISREG(st.st_mode) && st.st_size > 0 &&
                  st.st_size <= 16 * 1024 * 1024 &&
                  saveCameraVideo(source, st.st_size, destination.local8Bit().data(), rotate, *video);
        std::fclose(source);
        if (ok)
            return true;
        video->orientationKnown = false;
    }
    return copyFile(recorded, destination);
}
} // namespace tmm
