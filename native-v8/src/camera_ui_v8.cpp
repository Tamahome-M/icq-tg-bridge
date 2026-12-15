#include "camera_ui_v8.h"
#include "camera_cover.h"
#include "ui_language.h"
#include <qapplication.h>
#include <qdialog.h>
#include <qevent.h>
#include <qmetaobject.h>
#include <qobjectlist.h>
#include <qwidget.h>
#include <qpainter.h>
#include <ZKeyDef.h>
#include <dlfcn.h>
#include <cstring>
#include <cstdio>
namespace tmm {
namespace {
template <class T> T fn(void *value) {
    T result;
    std::memcpy(&result, &value, sizeof(result));
    return result;
}
bool named(QObject *object, const char *name) {
    return object && std::strcmp(object->className(), name) == 0;
}
void *cachedViewfinder(const void *model) {
    void *finder = 0;
    if (model)
        std::memcpy(&finder, static_cast<const char *>(model) + 0x1ac, sizeof(finder));
    return finder;
}
bool isRecording(void *model) {
    int state = 0;
    if (model)
        std::memcpy(&state, static_cast<char *>(model) + 564, sizeof(state));
    return state == 2;
}
bool resultView(QObject *object, bool video) {
    // Video-only service dialogs finish through frame 4 / VideoPreviewView.
    // The MMS-style VideoInsertView (frame 10) is another native path.
    // Photo mode 1 can return a byte buffer without any saved filename.
    return named(object, "CAM_UI_PhotoInsertView") || named(object, "CAM_UI_VideoInsertView") ||
           (video && named(object, "CAM_UI_VideoPreviewView"));
}
bool fire(int key) {
    return key == KEYCODE_CENTER_SELECT || key == KEYCODE_5;
}
} // namespace
CameraUiV8::CameraUiV8(QDialog *dialog, void *library, bool video)
    : QObject(0), dialog_(dialog), video_(video), valid_(false), sendingKey_(false),
      finishing_(false), timer_(0), heldKey_(0), done_(0), cancel_(0), model_(0), modelVtable_(0),
      dialogVtable_(0), videoVtable_(0), originalMode_(-1), requestedMode_(-1), cover_(0),
      redirectedFlip_(false), startedClosed_(false), savingVideo_(false) {
    if (!dialog || !library || sizeof(void *) != 4)
        return;
    void *create = dlsym(library, "CreateCameraDlg"),
         *cancel = dlsym(library, "_ZN10CAM_UI_Dlg6cancelEv"),
         *done = dlsym(library, "_ZN10CAM_UI_Dlg4doneEv"),
         *model = dlsym(library, "_ZN14CAM_UI_Manager11globalModelEv");
    void **table = static_cast<void **>(dlsym(library, "_ZTV10CAM_UI_Dlg"));
    modelVtable_ = static_cast<void **>(dlsym(library, "_ZTV18CAM_UI_GlobalModel"));
    void **actual = 0;
    std::memcpy(&actual, dialog, sizeof(actual));
    // The model state below is the exact field checked by this firmware's
    // VideoViewfinder::keyPressEvent. Refuse other layouts instead of guessing.
    if (!create || !cancel || !done || !model || !table || !modelVtable_ || actual != table + 2 ||
        reinterpret_cast<unsigned long>(create) - reinterpret_cast<unsigned long>(cancel) !=
            0x42e52c18UL - 0x42e51d0cUL ||
        reinterpret_cast<unsigned long>(done) - reinterpret_cast<unsigned long>(cancel) !=
            0x42e52954UL - 0x42e51d0cUL ||
        reinterpret_cast<unsigned long>(model) - reinterpret_cast<unsigned long>(cancel) !=
            0x42e532a8UL - 0x42e51d0cUL)
        return;
    done_ = fn<void (*)(void *)>(done);
    cancel_ = fn<void (*)(void *)>(cancel);
    model_ = fn<void *(*)(void *)>(model);
    dialogVtable_ = table + 2;
    valid_ = true;
    qApp->installEventFilter(this);
}
CameraUiV8::~CameraUiV8() {
    detach();
}
void CameraUiV8::detach() {
    if (qApp)
        qApp->removeEventFilter(this);
    if (timer_)
        killTimer(timer_);
    timer_ = heldKey_ = 0;
    pendingInsert_ = 0;
    if (originalMode_ >= 0) {
        if (char *mode = videoMode())
            std::memcpy(mode, &originalMode_, sizeof(originalMode_));
        originalMode_ = requestedMode_ = -1;
    }
    valid_ = false;
    delete cover_;
    cover_ = 0;
    if (redirectedFlip_ && qApp && dialog_)
        connect(qApp, SIGNAL(flipStatusChanged(int)), dialog_, SLOT(flipStatusChanged(int)));
    redirectedFlip_ = false;
}
bool CameraUiV8::valid() const {
    return valid_;
}
char *CameraUiV8::videoMode() const {
    if (!valid_ || !videoVtable_)
        return 0;
    char *model = static_cast<char *>(cameraModel());
    if (!model)
        return 0;
    // Embedded CAM_VideoSetup. Use the same selection as the native size
    // menu, only for this service dialog. The recorder reads it at +0xc8.
    char *setup = model + 0xa4;
    void **actual = 0;
    std::memcpy(&actual, setup, sizeof(actual));
    return actual == videoVtable_ + 2 ? setup + 0x24 : 0;
}
bool CameraUiV8::setVideoSize(void *library, bool compact) {
    if (!valid_ || !library || !video_ || !dialog_ || dialog_->isVisible())
        return false;
    void *limit = dlsym(library, "SetCameraVideoMaxLimitation");
    videoVtable_ = static_cast<void **>(dlsym(library, "_ZTV14CAM_VideoSetup"));
    if (!limit || !videoVtable_ || reinterpret_cast<unsigned long>(videoVtable_) -
            reinterpret_cast<unsigned long>(modelVtable_) != 0x42eaa1a8UL - 0x42ea9d98UL)
        return false;
    char *mode = videoMode();
    if (!mode)
        return false;
    // setMaxVideoResolution can lower the index but cannot raise a saved
    // QVGA selection to CIF. Match the two live recorder entries loaded
    // from ezx_camera.cfg, which can differ from the library defaults.
    int sizes[2][2];
    std::memcpy(sizes, reinterpret_cast<const char *>(videoVtable_) -
                (0x42eaa1a8UL - 0x42ea94bcUL), sizeof(sizes));
    const int width = compact ? 320 : 352, height = compact ? 240 : 288;
    int selected = 0;
    while (selected < 2 && (sizes[selected][0] != width || sizes[selected][1] != height))
        ++selected;
    if (selected == 2)
        return false;
    int current;
    std::memcpy(&current, mode, sizeof(current));
    if (current < 0 || current > 2)
        return false;
    if (originalMode_ < 0)
        originalMode_ = current;
    fn<void (*)(void *, int, int)>(limit)(static_cast<QDialog *>(dialog_), width, height);
    requestedMode_ = selected;
    std::memcpy(mode, &requestedMode_, sizeof(requestedMode_));
    return true;
}
bool CameraUiV8::enableCover(void *library, int seconds) {
    if (!valid_ || !dialog_ || !video_ || cover_ || !library || dialog_->isVisible())
        return false;
    // SAedition's GlobalModel chooses OverlayVF or PixmapVF once, at the
    // first request for a viewfinder. Never change its type underneath it.
    void *check = dlsym(library, "_ZN14CAM_UI_Manager12checkOverlayEv");
    void *model = cameraModel();
    if (!check || !model || reinterpret_cast<unsigned long>(check) -
            reinterpret_cast<unsigned long>(model_) != 0x42e52e30UL - 0x42e532a8UL)
        return false;
    unsigned char *manager = reinterpret_cast<unsigned char *>(static_cast<QDialog *>(dialog_)) + 208;
    if (cachedViewfinder(model) || manager[53] > 1)
        return false;
    CameraCover *cover = new CameraCover(seconds);
    // This exact dialog's stock slot pauses the recorder on close. Platform
    // still receives every flip, as do all other firmware clients.
    if (!cover->load(library) ||
        !disconnect(qApp, SIGNAL(flipStatusChanged(int)), dialog_, SLOT(flipStatusChanged(int)))) {
        delete cover;
        return false;
    }
    // checkOverlay sets this byte in this dialog's embedded CAM_UI_Manager.
    // Select the stock memory-backed preview before exec(). The hardware
    // preview flips the inner LCD independently of Qt paints. Keep the choice
    // through native teardown, which also checks it when disconnecting the VF.
    manager[53] = 0;
    redirectedFlip_ = true;
    cover_ = cover;
    return true;
}
bool CameraUiV8::setCoverClosed(bool closed) {
    if (!cover_)
        return false;
    heldKey_ = 0;
    if (!closed)
        cover_->close();
    else if (!finishing_ && !pendingInsert_ && !savingVideo_)
        return cover_->open() || (recording() && stopCoverRecording(viewfinder(dialog_)));
    return true;
}
bool CameraUiV8::coverActive() const {
    return cover_ && cover_->active();
}
QString CameraUiV8::coverStatus() const {
    return cover_ ? cover_->status() : QString::fromUtf8("Камера V8  ABI");
}
QString CameraUiV8::coverFailure() const {
    if (savingVideo_)
        return uiText("Камера не завершила запись");
    return cover_ ? cover_->failure() : uiText("Нет поддержки экрана V8");
}
bool CameraUiV8::stopCoverRecording(QWidget *target) {
    // A delayed result view or a stale LCD ACK must not dispatch Stop twice
    // or cancel the native recorder while it writes the final 3GP headers.
    if (savingVideo_)
        return true;
    savingVideo_ = true;
    videoStopTime_.start();
    if (invoke(target, "capturePauseLimitedTimeSlot()"))
        return true;
    savingVideo_ = false;
    return false;
}
bool CameraUiV8::pollCover() {
    if (!cover_ || !dialog_ || finishing_ || pendingInsert_ || sendingKey_)
        return true;
    if (savingVideo_)
        return videoStopTime_.elapsed() < 10000;
    if (!coverActive() && (!dialog_->isVisible() ||
                           (qApp->activeModalWidget() && qApp->activeModalWidget() != dialog_))) {
        cover_->close();
        return true;
    }
    void *model = cameraModel();
    const bool hidden = cover_->outerOnly();
    const bool running = isRecording(model);
    if (!cover_->tick(model, running))
        return running && stopCoverRecording(viewfinder(dialog_));
    if (innerFinder_ && hidden != cover_->outerOnly())
        innerFinder_->update();
    if (model && cover_->takeShutter()) {
        QWidget *target = viewfinder(dialog_);
        if (!target)
            return false;
        return shoot(target, running);
    }
    return true;
}
bool CameraUiV8::owns(QObject *object) const {
    QWidget *active = activeView();
    for (QObject *current = object; current; current = current->parent())
        if (current == dialog_ || current == active)
            return true;
    return false;
}
QWidget *CameraUiV8::activeView() const {
    if (!dialog_ || !dialogVtable_)
        return 0;
    void **actual = 0;
    std::memcpy(&actual, static_cast<QDialog *>(dialog_), sizeof(actual));
    if (actual != dialogVtable_)
        return 0;
    // CAM_UI_Dlg::done reads the current CAM_UI_Frame at +264, and its
    // CAM_UI_View pointer at +4. Native frames need not parent views to Dlg.
    void *frame = 0;
    std::memcpy(&frame, reinterpret_cast<char *>(static_cast<QDialog *>(dialog_)) + 264, 4);
    QWidget *view = 0;
    if (frame)
        std::memcpy(&view, static_cast<char *>(frame) + 4, 4);
    return view;
}
QWidget *CameraUiV8::viewfinder(QObject *object) const {
    const char *name = video_ ? "CAM_UI_VideoViewfinderView" : "CAM_UI_PhotoViewfinderView";
    for (QObject *current = object; current && current != dialog_; current = current->parent())
        if (named(current, name))
            return static_cast<QWidget *>(current);
    QWidget *active = activeView();
    if (named(active, name))
        return active;
    if (!dialog_)
        return 0;
    QObjectList *matches = dialog_->queryList(name);
    QWidget *result = 0;
    QObjectListIt item(*matches);
    for (QObject *current; (current = item.current()) != 0; ++item)
        if (static_cast<QWidget *>(current)->isVisible()) {
            result = static_cast<QWidget *>(current);
            break;
        }
    delete matches;
    return result;
}
void *CameraUiV8::cameraModel() const {
    if (!dialog_ || !model_ || !modelVtable_)
        return 0;
    void *model = model_(reinterpret_cast<char *>(static_cast<QDialog *>(dialog_)) + 208);
    if (!model)
        return 0;
    void **table = 0;
    std::memcpy(&table, model, sizeof(table));
    return table == modelVtable_ + 2 ? model : 0;
}
bool CameraUiV8::recording() const {
    return isRecording(cameraModel());
}
bool CameraUiV8::invoke(QObject *receiver, const char *name) {
    if (!receiver)
        return false;
    QMetaData *method = receiver->metaObject()->slot(name, true);
    if (!method)
        return false;
    (receiver->*(method->ptr))();
    return true;
}
void CameraUiV8::queueInsert(QWidget *widget) {
    pendingInsert_ = widget;
    if (!timer_)
        timer_ = startTimer(0);
}
void CameraUiV8::timerEvent(QTimerEvent *event) {
    if (event->timerId() != timer_)
        return;
    killTimer(timer_);
    timer_ = 0;
    QWidget *widget = pendingInsert_;
    pendingInsert_ = 0;
    if (!valid_ || !dialog_ || !widget || !widget->isVisible() || !resultView(widget, video_) ||
        !owns(widget) || finishing_)
        return;
    // Leave the native Show transition before accepting its result view;
    // never infer capture completion from a growing/partially written file.
    finishing_ = true;
    std::fprintf(stderr, "Camera UI: accepting completed %s\n", widget->className());
    if (named(widget, "CAM_UI_PhotoInsertView")) {
        // Follow the native Insert action, including the size check and the
        // view's completion signal, before the manager accepts the dialog.
        if (!invoke(widget, "insertSlot()"))
            std::fprintf(stderr, "Camera UI: photo insert slot unavailable\n");
        if (dialog_ && dialog_->isVisible())
            finishing_ = false; // Native size checks can leave a retryable view.
    } else
        done_(static_cast<QDialog *>(dialog_));
}
bool CameraUiV8::eventFilter(QObject *object, QEvent *event) {
    if (!valid_ || !dialog_ || finishing_)
        return false;
    // PixmapVF publishes the buffer first. Its event 1000 only emits
    // updateVF(), which would queue a Paint for every frame on the inside.
    // Coalesce publications until the next poll and the shell's Painted ACK.
    if (cover_ && cover_->outerOnly() && !pendingInsert_ && event->type() == QEvent::User &&
        named(object, "CAM_UI_PixmapVF") && object == cachedViewfinder(cameraModel())) {
        if (cover_->active())
            cover_->framePublished();
        return true;
    }
    // Replace only this video dialog's live VF, leaving the control widgets,
    // confirmation screen, and all other cameras alone.
    if (cover_ && !pendingInsert_ && event->type() == QEvent::Paint &&
        named(object, "CAM_UI_VFWidget") && owns(object) && viewfinder(object)) {
        QWidget *finder = static_cast<QWidget *>(object);
        innerFinder_ = finder;
        if (cover_->outerOnly()) {
            QPainter p(finder);
            p.fillRect(finder->rect(), Qt::black);
            p.setPen(Qt::white);
            const int inset = finder->width() / 6;
            p.drawText(inset, 0, finder->width() - 2 * inset, finder->height(),
                       Qt::AlignCenter | Qt::WordBreak, uiText("Используйте внешний экран"));
            return true;
        }
    }
    if (sendingKey_)
        return false;
    if (event->type() == QEvent::Show && resultView(object, video_)) {
        // showFrame may publish its current-frame pointer after Show. Resolve
        // ownership in the queued callback, once the native transition ends.
        queueInsert(static_cast<QWidget *>(object));
        return false;
    }
    if (event->type() != QEvent::KeyPress && event->type() != QEvent::KeyRelease)
        return false;
    // During native transitions/deletion the current-frame pointer can be
    // changing. Only key routing needs to inspect it, not arbitrary Qt events.
    if (!owns(object))
        return false;
    QKeyEvent *key = static_cast<QKeyEvent *>(event);
    const int code = key->key();
    if (savingVideo_ && (fire(code) || code == KEYCODE_SIDE_SELECT ||
                                     code == KEYCODE_IMAGING || code == KEYCODE_RSK))
        return true;
    if (coverActive()) {
        if (code == KEYCODE_SIDE_SELECT || code == KEYCODE_IMAGING) {
            if (event->type() == QEvent::KeyPress && !key->isAutoRepeat())
                cover_->press();
            return true;
        }
        if (fire(code))
            return true;
    }
    if (code == KEYCODE_LSK && named(object, "CAM_UI_PhotoInsertView")) {
        if (event->type() == QEvent::KeyPress && !key->isAutoRepeat())
            queueInsert(static_cast<QWidget *>(object));
        return true;
    }
    // The stock right softkey is Stop while recording, not Cancel. Keep
    // owning its release after stop changes the native recording state.
    bool stopKey = video_ && code == KEYCODE_RSK && (heldKey_ == code || recording());
    if ((!stopKey && code == KEYCODE_RSK) || code == KEYCODE_CLEAR || code == KEYCODE_END) {
        if (event->type() == QEvent::KeyPress && !key->isAutoRepeat() && !finishing_) {
            finishing_ = true;
            cancel_(static_cast<QDialog *>(dialog_));
        }
        return true;
    }
    if (!fire(code) && !stopKey)
        return false;
    if (event->type() == QEvent::KeyRelease) {
        if (heldKey_ == code)
            heldKey_ = 0;
        return true;
    }
    if (key->isAutoRepeat() || heldKey_ || finishing_)
        return true;
    QWidget *target = viewfinder(object);
    if (!target)
        return false;
    heldKey_ = code;
    shoot(target, video_ && recording());
    return true;
}
bool CameraUiV8::shoot(QWidget *target, bool stop) {
    if (stop) {
        // The stock center key pauses. This native slot instead stops and
        // finalizes the clip, exactly like Java's second Fire/5 action.
        return cover_ ? stopCoverRecording(target) : invoke(target, "capturePauseLimitedTimeSlot()");
    } else {
        if (video_) {
            // The dialog can reload its own saved selection during Show.
            if (requestedMode_ >= 0) {
                char *mode = videoMode();
                if (!mode)
                    return false;
                std::memcpy(mode, &requestedMode_, sizeof(requestedMode_));
            }
            startedClosed_ = coverActive();
        }
        sendingKey_ = true;
        QKeyEvent press(QEvent::KeyPress, KEYCODE_CENTER_SELECT, 0, 0);
        QKeyEvent release(QEvent::KeyRelease, KEYCODE_CENTER_SELECT, 0, 0);
        QApplication::sendEvent(target, &press);
        QApplication::sendEvent(target, &release);
        sendingKey_ = false;
        return true;
    }
}
} // namespace tmm
