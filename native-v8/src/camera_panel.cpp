#include "camera_panel.h"
#include <qpixmap.h>
#include <ZKeyDef.h>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <stdint.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <linux/fb.h>
#include <linux/motfb.h>

extern "C" int UTIL_GetFlipStatus();

namespace tmm {
CameraPanel::CameraPanel()
    : fd_(-1), error_(0), stage_("-"), map_(0), pixels_(0), original_(0), last_(0),
      length_(0), size_(0), written_(false) {}
CameraPanel::~CameraPanel() {
    release();
}
bool CameraPanel::onCover() const {
    // FB2 can be swapped to MAIN. Never draw there while it is reassigned.
    unsigned long panel = 0;
    return ioctl(fd_, FBIOGET_CURRENT_PANEL, &panel) == 0 && panel == CLI_PANEL;
}
bool CameraPanel::fail(const char *stage, int error) {
    std::fprintf(stderr, "Camera: open lid fb2 %s errno=%d\n", stage, error);
    stage_ = stage;
    error_ = error;
    release();
    return false;
}
bool CameraPanel::attach(const QPixmap &frame) {
    fd_ = ::open("/dev/fb/2", O_RDWR);
    if (fd_ < 0)
        return fail("open", errno);
    fcntl(fd_, F_SETFD, FD_CLOEXEC);
    fb_fix_screeninfo fix;
    fb_var_screeninfo var;
    std::memset(&fix, 0, sizeof(fix));
    std::memset(&var, 0, sizeof(var));
    if (ioctl(fd_, FBIOGET_FSCREENINFO, &fix) || ioctl(fd_, FBIOGET_VSCREENINFO, &var))
        return fail("info", errno);
    // Match the V8 QWS framebuffer exactly, including the six-bit components.
    std::fprintf(stderr, "Camera: fb2 %.16s %ux%u depth=%u line=%u memory=%u\n", fix.id,
                 var.xres, var.yres, var.bits_per_pixel, fix.line_length, fix.smem_len);
    if (std::memcmp(fix.id, "DISP3 BG", 8) || fix.type != FB_TYPE_PACKED_PIXELS ||
        var.xres != 240 || var.yres != 320 || var.xoffset || var.yoffset ||
        var.bits_per_pixel != 24 || var.red.offset != 12 || var.green.offset != 6 ||
        var.blue.offset != 0 || var.red.length != 6 || var.green.length != 6 ||
        var.blue.length != 6 || fix.line_length != 720 || fix.smem_len < 720 * 320 ||
        frame.depth() != 24 || frame.bytesPerLine() != 720)
        return fail("format", 0);
    if (!onCover())
        return fail("panel", 0);
    // mxcfb places the CLI after the primary image and a panel-dependent
    // gap. QLinuxFbScreen::connect also skips the prefix of the first page.
    unsigned prefix = fix.smem_start & 4095;
    size_ = fix.line_length * var.yres;
    length_ = prefix + size_;
    void *address = mmap(0, length_, PROT_READ | PROT_WRITE, MAP_SHARED, fd_, 0);
    if (address == MAP_FAILED)
        return fail("mmap", errno);
    map_ = static_cast<unsigned char *>(address);
    pixels_ = map_ + prefix;
    original_ = static_cast<unsigned char *>(std::malloc(size_ * 2));
    if (!original_)
        return fail("memory", ENOMEM);
    last_ = original_ + size_;
    std::memcpy(original_, pixels_, size_);
    return true;
}
bool CameraPanel::present(const QPixmap &frame, bool controlsChanged) {
    if (frame.width() != 240 || frame.height() != 320 || frame.depth() != 24 ||
        frame.bytesPerLine() != 720)
        return fail("size", 0);
    if (fd_ < 0 && !attach(frame))
        return false;
    if (UTIL_GetFlipStatus() != SYSTEM_FLIP_OPEN || !onCover())
        return fail("panel", 0);
    // Yield if openwindow took the display back, e.g. for an incoming call.
    if (written_ && std::memcmp(pixels_, last_, size_))
        return fail("busy", 0);
    // With the lid unfolded, the outside LCD is upside down relative to
    // the keypad. Only rotate the display copy, never the encoder input.
    const int margin = written_ && !controlsChanged ? (320 - 216) / 2 : 0;
    int first = 320, last = -1;
    unsigned char row[720];
    for (int y = 319 - margin; y >= margin; --y) {
        unsigned char *out = row;
        const unsigned char *src = frame.scanLine(y) + 720;
        for (int x = 0; x < 240; ++x) {
            src -= 3;
            *out++ = src[0];
            *out++ = src[1];
            *out++ = src[2];
        }
        int index = 319 - y;
        unsigned char *previous = last_ + 720 * index;
        if (!written_ || std::memcmp(previous, row, sizeof(row))) {
            std::memcpy(previous, row, sizeof(row));
            if (index < first)
                first = index;
            last = index;
        }
    }
    if (last < first)
        return true;
    std::memcpy(pixels_ + first * 720, last_ + first * 720, (last - first + 1) * 720);
    written_ = true;
    // SAedition mxcfb_ioctl and openwindow pass the enum by value. The
    // one-shot update automatically returns this panel to static mode.
    if (ioctl(fd_, FBIOSTATICIMAGE, UPDATE_STATIC_IMAGE))
        return fail("update", errno);
    stage_ = "ok";
    error_ = 0;
    return true;
}
void CameraPanel::release() {
    if (written_ && onCover() && !std::memcmp(pixels_, last_, size_)) {
        std::memcpy(pixels_, original_, size_);
        if (UTIL_GetFlipStatus() == SYSTEM_FLIP_OPEN &&
            ioctl(fd_, FBIOSTATICIMAGE, UPDATE_STATIC_IMAGE))
            std::fprintf(stderr, "Camera: fb2 restore failed errno=%d\n", errno);
    }
    written_ = false;
    std::free(original_);
    if (map_)
        munmap(map_, length_);
    if (fd_ >= 0)
        ::close(fd_);
    fd_ = -1;
    original_ = pixels_ = last_ = map_ = 0;
}
} // namespace tmm
