#ifndef TMM_NATIVE_CAMERA_CROP_H
#define TMM_NATIVE_CAMERA_CROP_H

#include <cstring>

namespace tmm {
// Source coordinates for the 216-pixel square on the camera-side LCD.
// The firmware can publish a new display range when recording starts.
struct CameraCrop {
    enum { Side = 216 };
    int width, height, left, span, rows;
    bool closed;
    unsigned short x[Side], outputRow[Side], sourceRow[Side];

    CameraCrop() : width(0), height(0), left(0), span(0), rows(0), closed(false) {}

    void set(int w, int h, bool folded) {
        if (w == width && h == height && folded == closed)
            return;
        width = w;
        height = h;
        closed = folded;
        span = w < h ? w : h;
        left = (w - span) / 2;
        const int top = (h - span) / 2;
        rows = 0;
        for (int i = 0; i < Side; ++i) {
            const int k = (2 * i + 1) * span / (2 * Side);
            x[i] = closed ? k : span - 1 - k;
            const int sy = top + (closed ? span - 1 - k : k);
            if (!rows || sy != sourceRow[rows - 1])
                sourceRow[rows++] = sy;
            outputRow[i] = rows - 1;
        }
    }

    // Copy each selected source row just once while the producer's slot is locked.
    void snapshot(const unsigned char *first, int pitch, int count,
                  unsigned char *out, int outPitch) const {
        for (int i = 0; i < rows; ++i)
            std::memcpy(out + i * outPitch, first + sourceRow[i] * pitch, count);
    }

    int chromaWidth() const { return ((left & 1) + span + 1) / 2; }
};
} // namespace tmm
#endif
