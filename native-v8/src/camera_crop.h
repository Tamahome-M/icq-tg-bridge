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

    // Pixel size and alpha handling are constant along a scanline. Process four
    // pixels per iteration to reduce loop and address updates on the V8's ARM.
    template <int Bytes, bool Opaque>
    void copyRgbRow(const unsigned char *row, unsigned char *out) const {
        if (!Opaque && closed && span == Side) {
            std::memcpy(out, row, Side * Bytes);
            return;
        }
        int i = 0;
        for (; i + 3 < Side; i += 4, out += 4 * Bytes) {
            copyPixel<Bytes, Opaque>(out, row, x[i]);
            copyPixel<Bytes, Opaque>(out + Bytes, row, x[i + 1]);
            copyPixel<Bytes, Opaque>(out + 2 * Bytes, row, x[i + 2]);
            copyPixel<Bytes, Opaque>(out + 3 * Bytes, row, x[i + 3]);
        }
        for (; i < Side; ++i, out += Bytes)
            copyPixel<Bytes, Opaque>(out, row, x[i]);
    }

    int chromaWidth() const { return ((left & 1) + span + 1) / 2; }

  private:
    template <int Bytes, bool Opaque>
    static void copyPixel(unsigned char *out, const unsigned char *row, unsigned pixel) {
        const unsigned char *p = row + pixel * Bytes;
        out[0] = p[0];
        out[1] = p[1];
        if (Bytes == 3)
            out[2] = Opaque ? p[2] | 0xfc : p[2];
    }
};
} // namespace tmm
#endif
