#ifndef TMM_NATIVE_CAMERA_COVER_H
#define TMM_NATIVE_CAMERA_COVER_H
#include "camera_panel.h"
#include "camera_crop.h"
#include <qobject.h>
#include <qdatetime.h>
#include <qpixmap.h>
#include <qarray.h>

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
    // Keep the inner notice stable across startup, flips and missing frames.
    bool outerOnly() const { return active() || !panelFailed_; }
    void framePublished() { freshFrame_ = true; }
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
    struct FrameRead;
    bool copyImage(void *image, FrameRead *read = 0);
    bool copyPixmap(FrameRead &read);
    unsigned char *reserveRows(int stride);
    bool drawControls(bool hasFrame);
    bool updateSurface(bool controlsChanged);
    bool fail(const char *reason);
    void send(int code, int value);
    struct Api;
    Api *api_;
    QObject *client_;
    unsigned long share_[9];
    QPixmap shared_, frame_;
    CameraCrop crop_;
    QByteArray rows_;
    CameraPanel panel_;
    bool constructed_, created_, ready_, waiting_, shown_, lost_;
    bool recording_, pending_, stopping_, starting_;
    bool panelFailed_, sentFrame_, configured_;
    bool checkedIndicators_, indicators_, freshFrame_;
    const char *source_, *cliState_, *failure_;
    int width_, height_, format_, previewWidth_, previewHeight_;
    int limit_, lastPress_, lastSend_, lastAck_, missingModelSince_;
    int controlsSecond_, misses_, retries_;
    QTime session_, elapsed_, panelTime_, lastFrame_;
};
} // namespace tmm
#endif
