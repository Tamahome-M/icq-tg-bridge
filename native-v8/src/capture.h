#ifndef TMM_NATIVE_CAPTURE_H
#define TMM_NATIVE_CAPTURE_H
#include "camera_lid_lease.h"
#include <qdatetime.h>
#include <qobject.h>
#include <qstring.h>
#include <qstringlist.h>
#include <qtimer.h>
class QWidget;
class QDialog;
namespace tmm {
class VoiceCapture;
class CameraUiV8;
struct CameraVideoInfo;
class CaptureController : public QObject {
    Q_OBJECT
  public:
    explicit CaptureController(QObject *parent = 0);
    ~CaptureController();
    void setWindow(QWidget *window);
    void setProfile(const QString &size, const QString &encoding);
    void setVoiceBitrate(unsigned bitrate);
    static QStringList supportedSizes();
    static QStringList supportedEncodings();
    void capturePhoto(const QString &destination);
    void recordVoice(const QString &destination, int seconds);
    void recordVideo(const QString &destination, int seconds = 30, bool useCover = false,
                     bool compact = false);
    bool setCoverClosed(bool closed);
    bool coverActive() const;
    QString coverStatus() const { return coverStatus_; }
    bool originalOrientation() const { return originalOrientation_; }
    void stop();
    void cancel();
    bool busy() const;
    unsigned durationSeconds() const;
  signals:
    void ready(const QString &path, const QString &mime);
    void error(const QString &reason);
    void cancelled();
    void videoDialogClosed();
  private slots:
    void poll();

  private:
    void camera(const QString &destination, bool video, int seconds, bool useCover = false,
                bool compact = false);
    void openCamera(bool video, bool useCover, bool compact);
    void discardPendingCamera();
    QString cameraFileName(QDialog *) const;
    bool saveCameraResult(QDialog *, const QString &destination, CameraVideoInfo *video = 0,
                          bool rotate = false) const;
    static void fitPhotoSize(int &width, int &height, int maximumWidth, int maximumHeight);
    QWidget *window_;
    QDialog *dialog_;
    CameraUiV8 *videoUi_; // Only while the opted-in dialog is executing.
    bool coverFailed_, originalOrientation_;
    CameraLidLease lidLease_;
    QTime leaseStart_;
    bool waitingForLease_, pendingCompact_, pendingClosed_;
    bool busy_, cancelled_;
    void *cameraLibrary_, *cameraEngineLibrary_;
    void *(*globalModel_)(void *);
    void **recorderVtable_;
    int (*setVideoLength_)(void *, int);
    VoiceCapture *voice_;
    QTimer timer_;
    QString destination_, size_, encoding_, coverStatus_;
    unsigned voiceBitrate_, duration_;
    int videoSeconds_;
};
} // namespace tmm
#endif
