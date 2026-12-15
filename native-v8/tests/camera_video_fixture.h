#ifndef TMM_TEST_CAMERA_VIDEO_FIXTURE_H
#define TMM_TEST_CAMERA_VIDEO_FIXTURE_H
#include "capture_media.h"
#include <cassert>
#include <string>
#include <sys/stat.h>
#include <unistd.h>

// Feed the actual streaming writer, then use its output for the next test.
// A failed orientation still produces a complete, byte-identical recording.
static bool copyCameraFixture(const char *path, bool rotate, unsigned &w, unsigned &h,
                              tmm::CameraVideoInfo *details = 0) {
    FILE *in = std::fopen(path, "rb");
    assert(in);
    struct stat st;
    assert(!fstat(fileno(in), &st));
    std::string out = std::string(path) + ".copy";
    tmm::CameraVideoInfo info;
    bool ok = tmm::saveCameraVideo(in, st.st_size, out.c_str(), rotate, info);
    assert(!std::fclose(in));
    if (details)
        *details = info;
    w = info.width;
    h = info.height;
    if (ok)
        assert(!std::rename(out.c_str(), path));
    else
        unlink(out.c_str());
    return ok && info.orientationKnown;
}
#endif
