#include "camera_video_fixture.h"
#include <cassert>
#include <cstdio>
#include <cstring>
#include <unistd.h>
#include <cstdlib>
#include <vector>
static void put32(FILE *f, unsigned n) {
    for (int i = 3; i >= 0; --i)
        std::fputc((n >> (i * 8)) & 255, f);
}
static void box(FILE *f, const char *name, unsigned size) {
    put32(f, size);
    assert(std::fwrite(name, 1, 4, f) == 4);
}
static void track(FILE *f, const char *type, unsigned version, bool quarter, bool cif = false) {
    unsigned offset = version ? 52 : 40;
    const unsigned clockSize = version ? 40 : 28;
    const unsigned mediaSize = 28 + (cif ? 88 + clockSize : 0);
    box(f, "trak", 8 + 8 + offset + 44 + mediaSize);
    box(f, "tkhd", 8 + offset + 44);
    std::fputc(version, f);
    for (unsigned i = 1; i < offset; ++i)
        std::fputc(0, f);
    const unsigned identity[] = {65536, 0, 0, 0, 65536, 0, 0, 0, 0x40000000};
    const unsigned rotated[] = {0, 65536, 0, 0xffff0000, 0, 0, (cif ? 240u : 288u) << 16, 0, 0x40000000};
    for (int i = 0; i < 9; ++i)
        put32(f, quarter ? rotated[i] : identity[i]);
    put32(f, (cif ? 320 : 352) << 16);
    put32(f, (cif ? 240 : 288) << 16);
    box(f, "mdia", mediaSize);
    box(f, "hdlr", 20);
    put32(f, 0);
    put32(f, 0);
    assert(std::fwrite(type, 1, 4, f) == 4);
    if (cif) {
        box(f, "mdhd", clockSize);
        put32(f, version << 24);
        for (unsigned i = 0; i < (version ? 4u : 2u); ++i)
            put32(f, 0);
        put32(f, 30000);
        if (version)
            put32(f, 0);
        put32(f, 4004);
        box(f, "minf", 88);
        box(f, "stbl", 80);
        box(f, "stsz", 20);
        put32(f, 0);
        put32(f, 1);
        put32(f, 4);
        box(f, "stsd", 52);
        put32(f, 0);
        put32(f, 1);
        box(f, "s263", 36);
        for (int i = 0; i < 6; ++i)
            put32(f, 0);
        put32(f, (352 << 16) | 288);
    }
}
static unsigned contents(const char *path, unsigned char *out) {
    FILE *f = std::fopen(path, "rb");
    assert(f);
    unsigned size = std::fread(out, 1, 512, f);
    assert(size < 512 && !std::fclose(f));
    return size;
}
static void orientation(const char *path, unsigned version, bool cif = false) {
    FILE *f = std::fopen(path, "wb");
    assert(f);
    box(f, "mdat", 12);
    put32(f, 0x10203040);
    box(f, "moov", 1);
    put32(f, 0);
    put32(f, 0); // fill in extended size after both tracks
    track(f, "soun", 0, false);
    unsigned pos = std::ftell(f) + 16 + (version ? 52 : 40);
    track(f, "vide", version, version == 1, cif);
    unsigned size = std::ftell(f);
    assert(!std::fseek(f, 24, SEEK_SET));
    put32(f, size - 12);
    assert(!std::fclose(f));
    unsigned char before[512], after[512];
    bool truncated;
    assert(contents(path, before) == size && tmm::hasCompleteCameraVideo(path, truncated) && !truncated);
    unsigned width = 0, height = 0;
    tmm::CameraVideoInfo details;
    assert(copyCameraFixture(path, false, width, height, &details));
    assert(details.frames == (cif ? 4u : 0u) && details.fpsTenths == (cif ? 300u : 0u));
    assert(width == 352 && height == 288);
    assert(contents(path, after) == size && !std::memcmp(before, after, size));
    assert(copyCameraFixture(path, true, width, height));
    assert(contents(path, after) == size && !std::memcmp(before, after, pos));
    assert(!std::memcmp(before + pos + 32, after + pos + 32, size - pos - 32));
    const unsigned char *m = after + pos;
    if (!version) {
        assert(m[0] == 255 && m[1] == 255 && m[16] == 255 && m[17] == 255);
        if (cif)
            assert(m[24] == 1 && m[25] == 64 && m[28] == 0 && m[29] == 240);
        else
            assert(m[24] == 1 && m[25] == 96 && m[28] == 1 && m[29] == 32);
    } else {
        assert(m[4] == 255 && m[5] == 255 && m[12] == 0 && m[13] == 1);
        assert(m[24] == 0 && m[25] == 0 && m[28] == 1 && m[29] == (cif ? 64 : 96));
    }
    assert(copyCameraFixture(path, true, width, height));
    assert(contents(path, after) == size && !std::memcmp(before, after, size));
    f = std::fopen(path, "r+b");
    assert(f && !std::fseek(f, pos + 8, SEEK_SET));
    put32(f, 42); // invalid perspective component
    assert(!std::fclose(f));
    assert(contents(path, before) == size);
    assert(!copyCameraFixture(path, true, width, height));
    assert(contents(path, after) == size && !std::memcmp(before, after, size));
    assert(!truncate(path, size - 1));
    assert(!tmm::hasCompleteCameraVideo(path, truncated) && truncated);
    assert(!copyCameraFixture(path, true, width, height));
}
static void movie(const char *p, unsigned version, unsigned timescale, unsigned long long duration,
                  bool extended) {
    FILE *f = std::fopen(p, "wb");
    assert(f);
    unsigned body = version ? 32 : 20;
    put32(f, extended ? 1 : 16 + body);
    std::fwrite("moov", 1, 4, f);
    if (extended) {
        put32(f, 0);
        put32(f, 24 + body);
    }
    put32(f, 8 + body);
    std::fwrite("mvhd", 1, 4, f);
    std::fputc(version, f);
    for (int i = 0; i < 3 + (version ? 16 : 8); ++i)
        std::fputc(0, f);
    put32(f, timescale);
    if (version)
        put32(f, duration >> 32);
    put32(f, duration);
    assert(!std::fclose(f));
}
// Put the first eight bytes of the matrix at the end of the writer's
// first block. Check the immutable firmware buffer and both output blocks.
static void splitMatrix(const char *path) {
    FILE *f = std::fopen(path, "wb");
    assert(f);
    const unsigned pad = 8120, trackSize = 8 + 8 + 40 + 44 + 28;
    box(f, "free", pad);
    for (unsigned i = 8; i < pad; ++i)
        std::fputc('F', f);
    box(f, "moov", 8 + trackSize);
    track(f, "vide", 0, false);
    assert(!std::fclose(f));
    std::vector<unsigned char> bytes(pad + 8 + trackSize);
    f = std::fopen(path, "rb");
    assert(f && std::fread(&bytes[0], 1, bytes.size(), f) == bytes.size() && !std::fclose(f));
    std::vector<unsigned char> original(bytes), written(bytes.size());
    FILE *source = fmemopen(&bytes[0], bytes.size(), "rb");
    tmm::CameraVideoInfo info;
    assert(source && tmm::saveCameraVideo(source, bytes.size(), path, true, info));
    assert(!std::fclose(source) && info.orientationKnown && info.width == 352 && bytes == original);
    f = std::fopen(path, "rb");
    assert(f && std::fread(&written[0], 1, written.size(), f) == written.size() && !std::fclose(f));
    const unsigned matrix = pad + 64;
    assert(matrix < 8192 && matrix + 32 > 8192);
    assert(!std::memcmp(&written[0], &bytes[0], matrix));
    assert(!std::memcmp(&written[matrix + 32], &bytes[matrix + 32], written.size() - matrix - 32));
    assert(written[matrix] == 255 && written[matrix + 16] == 255 && written[matrix + 24] == 1);
    bytes[matrix + 8] = 42; // Unknown perspective. Save every original byte.
    source = fmemopen(&bytes[0], bytes.size(), "rb");
    assert(source && tmm::saveCameraVideo(source, bytes.size(), path, true, info));
    assert(!std::fclose(source) && !info.orientationKnown);
    f = std::fopen(path, "rb");
    assert(f && std::fread(&written[0], 1, written.size(), f) == written.size() && !std::fclose(f));
    assert(written == bytes);
}
int main(int argc, char **argv) {
    char path[] = "/tmp/tmm-media-meta-XXXXXX";
    int fd = mkstemp(path);
    assert(fd >= 0);
    close(fd);
    splitMatrix(path);
    orientation(path, 0);
    orientation(path, 1);
    orientation(path, 1, true);
    orientation(path, 0, true); // V8 CIF stream presented at 320x240
    movie(path, 0, 1000, 12345, false);
    unsigned w, h;
    assert(!copyCameraFixture(path, true, w, h));
    assert(tmm::captureDuration(path) == 13);
    movie(path, 1, 1000, 30000, true);
    assert(tmm::captureDuration(path) == 30);
    movie(path, 0, 0, 30000, false);
    assert(!tmm::captureDuration(path));
    movie(path, 1, 1000, 0xffffffffffffffffULL, false);
    assert(!tmm::captureDuration(path));
    FILE *f = std::fopen(path, "wb");
    put32(f, 4);
    std::fwrite("moov", 1, 4, f);
    std::fclose(f);
    assert(!tmm::captureDuration(path));
    f = std::fopen(path, "wb");
    std::fwrite("#!AMR\n", 1, 6, f);
    std::fputc(0x1c, f);
    std::fputc(0, f);
    std::fclose(f);
    assert(!tmm::captureDuration(path));
    if (argc == 2)
        assert(tmm::captureDuration(argv[1]) == 1);
    unlink(path);
    std::puts("capture: duration, AMR, tkhd v0/v1, rotated video, intact audio, bad boxes PASS");
    return 0;
}
