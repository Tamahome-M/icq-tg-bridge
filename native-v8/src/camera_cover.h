#ifndef TMM_NATIVE_CAMERA_COVER_H
#define TMM_NATIVE_CAMERA_COVER_H
#include "camera_panel.h"
#include <qobject.h>
#include <qdatetime.h>
#include <qpixmap.h>

namespace tmm {
// One video dialog, possibly several close/open cycles. All camera actions
// run in the UI timer, never on the CLI message stack.
class CameraCover : public QObject {
    Q_OBJECT
  public:
    explicit CameraCover(int seconds);
    ~CameraCover();
    bool load(void *library);
    bool open();
    void close();
    bool active() const;
    bool tick(void *model, bool recording);
    QString status() const;
    QString failure() const;
    void press();
    bool takeShutter();

  private slots:
    void sessionReady();
    void message(int code, int value);

  private:
    bool createSurface();
    bool prepareFrame();
    bool copyFrame(void *model);
    bool copyImage(void *image);
    bool drawControls(bool hasFrame);
    bool updateSurface(bool controlsChanged);
    bool fail(const char *reason);
    void send(int code, int value);
    struct Api;
    Api *api_;
    QObject *client_;
    unsigned long share_[9];
    QPixmap shared_, frame_;
    CameraPanel panel_;
    bool constructed_, created_, ready_, waiting_, shown_, lost_;
    bool recording_, pending_, stopping_, starting_;
    bool panelFailed_, sentFrame_, configured_;
    const char *source_, *cliState_, *failure_;
    int width_, height_, format_, previewWidth_, previewHeight_;
    int limit_, lastPress_, lastSend_, lastAck_;
    int controlsSecond_, misses_, retries_;
    QTime session_, elapsed_, panelTime_, lastFrame_;
};
} // namespace tmm
#endif
