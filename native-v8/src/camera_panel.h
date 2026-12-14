#ifndef TMM_NATIVE_CAMERA_PANEL_H
#define TMM_NATIVE_CAMERA_PANEL_H
class QPixmap;
namespace tmm {
// The CLI panel holds a static image while the keypad is exposed. Publish
// individual frames without changing the display routing or power policy.
class CameraPanel {
  public:
    CameraPanel();
    ~CameraPanel();
    bool present(const QPixmap &frame, bool controlsChanged = true);
    // openwindow paints its own camera indicators over every shared frame.
    enum { IndicatorHeight = 28 };
    static bool copyIndicators(const QPixmap &acknowledged, QPixmap &frame);
    void release();
    const char *stage() const { return stage_; }
    int error() const { return error_; }

  private:
    CameraPanel(const CameraPanel &);
    CameraPanel &operator=(const CameraPanel &);
    bool attach(const QPixmap &frame, bool readOnly = false);
    bool fail(const char *stage, int error);
    bool onCover() const;
    int fd_, error_;
    const char *stage_;
    unsigned char *map_, *pixels_, *original_, *last_;
    unsigned length_, size_;
    bool written_;
};
} // namespace tmm
#endif
