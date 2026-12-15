#include "capture_media.h"
#include <cstdio>
#include <cstring>
#include <stdint.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/stat.h>
namespace tmm {
namespace {
uint32_t u32(const unsigned char *p) {
    return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | p[3];
}
uint64_t u64(const unsigned char *p) {
    return (uint64_t(u32(p)) << 32) | u32(p + 4);
}
bool read(FILE *f, unsigned long at, void *out, unsigned count) {
    return !std::fseek(f, at, SEEK_SET) && std::fread(out, 1, count, f) == count;
}
struct Box {
    unsigned long data, end;
    unsigned char type[4];
    bool is(const char *name) const { return std::memcmp(type, name, 4) == 0; }
    bool get(FILE *f, unsigned offset, void *out, unsigned count) const {
        return offset <= end - data && count <= end - data - offset &&
               read(f, data + offset, out, count);
    }
};
bool next(FILE *f, unsigned long &at, unsigned long end, unsigned &budget, Box &box, bool *truncated = 0) {
    unsigned char bytes[8];
    if (!budget || at + 8 > end || !read(f, at, bytes, 8))
        return false;
    --budget;
    std::memcpy(box.type, bytes + 4, 4);
    uint64_t size = u32(bytes);
    unsigned head = 8;
    if (size == 1) {
        if (at + 16 > end || !read(f, at + 8, bytes, 8))
            return false;
        size = u64(bytes);
        head = 16;
    } else if (!size)
        size = end - at;
    if (size < head || size > end - at) {
        if (truncated && size > end - at &&
            (box.is("ftyp") || box.is("mdat") || box.is("moov") || box.is("free")))
            *truncated = true;
        return false;
    }
    box.data = at + head;
    at += static_cast<unsigned long>(size);
    box.end = at;
    return true;
}
bool findBox(FILE *f, const Box &parent, unsigned &budget, const char *type, Box &box) {
    unsigned long at = parent.data;
    while (next(f, at, parent.end, budget, box))
        if (box.is(type))
            return true;
    return false;
}
bool getMovie(FILE *f, unsigned &budget, Box &movie, unsigned long size = 0) {
    if (!size) {
        struct stat st;
        if (fstat(fileno(f), &st) || !S_ISREG(st.st_mode) || st.st_size < 8 ||
            st.st_size > 16 * 1024 * 1024)
            return false;
        size = static_cast<unsigned long>(st.st_size);
    }
    Box file = {0, size, {0}};
    return findBox(f, file, budget, "moov", movie);
}
bool mediaClock(FILE *f, const Box &box, uint32_t &scale, uint64_t &duration) {
    unsigned char header[32];
    if (!box.get(f, 0, header, 20))
        return false;
    if (header[0] == 0) {
        scale = u32(header + 12);
        duration = u32(header + 16);
    } else if (header[0] == 1 && box.get(f, 0, header, 32)) {
        scale = u32(header + 20);
        duration = u64(header + 24);
    } else
        return false;
    return scale && duration && duration <= uint64_t(scale) * 3600;
}
unsigned movieDuration(FILE *f) {
    unsigned budget = 10000;
    Box movie, mvhd;
    uint32_t scale;
    uint64_t duration;
    if (!getMovie(f, budget, movie) || !findBox(f, movie, budget, "mvhd", mvhd) ||
        !mediaClock(f, mvhd, scale, duration))
        return 0;
    return static_cast<unsigned>((duration + scale - 1) / scale);
}
void put32(unsigned char *p, uint32_t value) {
    for (int i = 3; i >= 0; --i) {
        p[i] = static_cast<unsigned char>(value);
        value >>= 8;
    }
}
bool videoHeader(FILE *f, unsigned size, Box &tkhd, Box &media) {
    unsigned budget = 10000;
    Box movie, track, handler;
    if (!getMovie(f, budget, movie, size))
        return false;
    unsigned long at = movie.data;
    while (next(f, at, movie.end, budget, track)) {
        unsigned char type[4];
        if (track.is("trak") && findBox(f, track, budget, "mdia", media) &&
            findBox(f, media, budget, "hdlr", handler) && handler.get(f, 8, type, 4) &&
            !std::memcmp(type, "vide", 4))
            return findBox(f, track, budget, "tkhd", tkhd);
    }
    return false;
}
// Read just the sample count and track clock after Stop. No per-frame logging.
void frameRate(FILE *f, const Box &media, const Box &table, unsigned sourceSize, CameraVideoInfo &info) {
    unsigned budget = 128;
    Box sizes, mdhd;
    unsigned char header[12];
    uint32_t scale;
    uint64_t duration;
    if (!findBox(f, media, budget, "mdhd", mdhd) || !mediaClock(f, mdhd, scale, duration) ||
        !findBox(f, table, budget, "stsz", sizes) || !sizes.get(f, 0, header, sizeof(header)) ||
        u32(header))
        return;
    unsigned count = u32(header + 8), fixed = u32(header + 4);
    if (!count || count > sourceSize ||
        (fixed ? uint64_t(count) * fixed > sourceSize : count > (sizes.end - sizes.data - 12) / 4))
        return;
    uint64_t rate = (uint64_t(count) * 10 * scale + duration / 2) / duration;
    if (rate && rate <= 10000) {
        info.frames = count;
        info.fpsTenths = static_cast<unsigned>(rate);
    }
}
void encodedVideo(FILE *f, const Box &media, unsigned sourceSize, CameraVideoInfo &video) {
    // SAedition sets tkhd's presentation box to 320x240 even for CIF.
    // The visual sample description contains the actual encoder dimensions.
    unsigned budget = 128;
    Box info, table, descriptions, entry;
    unsigned char header[8], size[4];
    if (!findBox(f, media, budget, "minf", info) || !findBox(f, info, budget, "stbl", table))
        return;
    frameRate(f, media, table, sourceSize, video);
    if (!findBox(f, table, budget, "stsd", descriptions) ||
        !descriptions.get(f, 0, header, 8) || header[0] || u32(header + 4) != 1)
        return;
    unsigned long at = descriptions.data + 8;
    if (!next(f, at, descriptions.end, budget, entry) ||
        !(entry.is("s263") || entry.is("mp4v") || entry.is("avc1")) ||
        !entry.get(f, 24, size, 4))
        return;
    unsigned w = u32(size) >> 16, h = u32(size) & 0xffff;
    if (w && h) {
        video.width = w;
        video.height = h;
    }
}
bool orientation(FILE *f, unsigned size, bool rotate, CameraVideoInfo &info,
                 unsigned &patchAt, unsigned char *m) {
    Box tkhd, media;
    unsigned char version;
    if (!videoHeader(f, size, tkhd, media) || !tkhd.get(f, 0, &version, 1) || version > 1)
        return false;
    // tkhd v1 has two 64-bit timestamps and a 64-bit duration.
    const unsigned offset = version ? 52 : 40;
    if (!tkhd.get(f, offset, m, 44))
        return false;
    uint32_t w = u32(m + 36), h = u32(m + 40);
    if (!w || !h || (w | h) & 0x8000ffffU)
        return false;
    info.width = w >> 16;
    info.height = h >> 16;
    encodedVideo(f, media, size, info);
    if (!rotate)
        return true;
    // Matrix translations must stay in presentation coordinates (w, h).
    // Compose the existing quarter turn with 180 degrees. 16.16 matrix
    // coefficients, 2.30 perspective terms. Leave other transforms alone.
    const uint32_t one = 0x10000, neg = 0xffff0000U;
    uint32_t a = u32(m), b = u32(m + 4), c = u32(m + 12), d = u32(m + 16);
    if (u32(m + 8) || u32(m + 20) || u32(m + 32) != 0x40000000 ||
        !((a == d && (a == one || a == neg) && !b && !c) ||
          (b == 0U - c && (b == one || b == neg) && !a && !d)))
        return false;
    put32(m, 0U - a);
    put32(m + 4, 0U - b);
    put32(m + 12, 0U - c);
    put32(m + 16, 0U - d);
    put32(m + 24, a == one ? w : c == one ? h : 0);
    put32(m + 28, b == one ? w : d == one ? h : 0);
    patchAt = tkhd.data + offset;
    return true;
}
} // namespace
bool saveCameraVideo(FILE *source, unsigned size, const char *destination, bool rotate,
                     CameraVideoInfo &info) {
    info = CameraVideoInfo();
    if (!source || !size || size > 16 * 1024 * 1024)
        return false;
    unsigned patchAt = 0;
    unsigned char matrix[44];
    info.orientationKnown = orientation(source, size, rotate, info, patchAt, matrix);
    if (std::fseek(source, 0, SEEK_SET))
        return false;
    FILE *out = std::fopen(destination, "wb");
    if (!out)
        return false;
    unsigned char buffer[8192];
    unsigned at = 0;
    while (at < size) {
        unsigned count = size - at < sizeof(buffer) ? size - at : sizeof(buffer);
        if (std::fread(buffer, 1, count, source) != count)
            break;
        if (rotate && info.orientationKnown && patchAt < at + count && at < patchAt + 32) {
            unsigned first = at > patchAt ? at : patchAt;
            unsigned end = at + count < patchAt + 32 ? at + count : patchAt + 32;
            std::memcpy(buffer + (first - at), matrix + (first - patchAt), end - first);
        }
        if (std::fwrite(buffer, 1, count, out) != count)
            break;
        at += count;
    }
    return std::fclose(out) == 0 && at == size;
}
bool hasCompleteCameraVideo(const char *path, bool &truncated) {
    truncated = false;
    if (!path)
        return false;
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0)
        return false;
    FILE *in = fdopen(fd, "rb");
    if (!in) {
        close(fd);
        return false;
    }
    struct stat st;
    Box tkhd, media;
    bool ok = !fstat(fd, &st) && S_ISREG(st.st_mode) && st.st_size >= 8 &&
              st.st_size <= 16 * 1024 * 1024;
    bool data = false;
    if (ok) {
        unsigned budget = 10000;
        unsigned long at = 0, end = static_cast<unsigned long>(st.st_size);
        Box box;
        while (next(in, at, end, budget, box, &truncated))
            if (box.is("mdat") && box.end > box.data)
                data = true;
        unsigned char version, dimensions[8];
        ok = at == end && data && videoHeader(in, end, tkhd, media) &&
             tkhd.get(in, 0, &version, 1) && version <= 1 &&
             tkhd.get(in, version == 1 ? 88 : 76, dimensions, sizeof(dimensions)) &&
             u32(dimensions) != 0 && u32(dimensions + 4) != 0;
    }
    std::fclose(in);
    return ok;
}
unsigned captureDuration(const char *path) {
    if (!path)
        return 0;
    FILE *f = std::fopen(path, "rb");
    if (!f)
        return 0;
    struct stat st;
    if (fstat(fileno(f), &st) || !S_ISREG(st.st_mode) || st.st_size < 6 ||
        st.st_size > 16 * 1024 * 1024) {
        std::fclose(f);
        return 0;
    }
    unsigned char magic[6];
    unsigned result = 0;
    if (read(f, 0, magic, 6) && !std::memcmp(magic, "#!AMR\n", 6)) {
        const unsigned sizes[] = {12, 13, 15, 17, 19, 20, 26, 31, 5, 0, 0, 0, 0, 0, 0, 0};
        unsigned frames = 0;
        unsigned long at = 6;
        bool valid = true;
        while (at < static_cast<unsigned long>(st.st_size) && frames < 180000) {
            int toc = std::fgetc(f);
            if (toc < 0 || (toc & 0x83)) {
                valid = false;
                break;
            }
            unsigned mode = (toc >> 3) & 15;
            if (mode > 8 && mode != 15) {
                valid = false;
                break;
            }
            unsigned count = sizes[mode];
            if (at + 1 + count > static_cast<unsigned long>(st.st_size) ||
                std::fseek(f, count, SEEK_CUR)) {
                valid = false;
                break;
            }
            at += 1 + count;
            ++frames;
        }
        if (valid && at == static_cast<unsigned long>(st.st_size))
            result = (frames + 49) / 50;
    } else {
        result = movieDuration(f);
    }
    std::fclose(f);
    return result;
}
} // namespace tmm
