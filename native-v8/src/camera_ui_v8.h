#ifndef TMM_NATIVE_CAMERA_UI_V8_H
#define TMM_NATIVE_CAMERA_UI_V8_H
#include <qobject.h>
#include <qguardedptr.h>
#include <qdatetime.h>
class QDialog;
class QWidget;
namespace tmm {
class CameraCover;
// Keeps Motorola's viewfinder, while using the same shoot/start/stop/cancel
// actions as the Java client. Scope this object around CAM_UI_Dlg::exec().
class CameraUiV8 : public QObject {
  public:
    CameraUiV8(QDialog *dialog, void *cameraLibrary, bool video);
    ~CameraUiV8();
    void detach();
    bool valid() const;
    bool enableCover(void *library, int seconds);
    bool setCoverClosed(bool closed);
    bool coverActive() const;
    bool startedClosed() const { return startedClosed_; }
    bool setVideoSize(void *library, bool compact);
    QString coverStatus() const;
    QString coverFailure() const;
    bool pollCover();

  protected:
    bool eventFilter(QObject *, QEvent *);
    void timerEvent(QTimerEvent *);

  private:
    bool owns(QObject *) const;
    QWidget *activeView() const;
    QWidget *viewfinder(QObject *) const;
    void *cameraModel() const;
    char *videoMode() const;
    bool shoot(QWidget *target, bool stop);
    bool stopCoverRecording(QWidget *target);
    bool recording() const;
    static bool invoke(QObject *, const char *);
    void queueInsert(QWidget *);
    QGuardedPtr<QDialog> dialog_;
    QGuardedPtr<QWidget> pendingInsert_;
    QGuardedPtr<QWidget> innerFinder_;
    bool video_, valid_, sendingKey_, finishing_;
    int timer_, heldKey_;
    void (*done_)(void *);
    void (*cancel_)(void *);
    void *(*model_)(void *);
    void **modelVtable_;
    void **dialogVtable_;
    void **videoVtable_;
    int originalMode_, requestedMode_;
    CameraCover *cover_;
    bool redirectedFlip_, startedClosed_;
    bool savingVideo_;
    QTime videoStopTime_;
};
} // namespace tmm
#endif
