#ifndef TMM_NATIVE_CAPTURE_MEDIA_H
#define TMM_NATIVE_CAPTURE_MEDIA_H
#include <cstdio>
namespace tmm {
// Bounded metadata reader; no decoder or audio device is opened. Returns zero
// for malformed, unsupported or excessively large files.
unsigned captureDuration(const char *path);
// For orphaned camera files only: require a whole box sequence and a video track.
bool hasCompleteCameraVideo(const char *path, bool &truncated);
struct CameraVideoInfo {
    unsigned width, height, frames, fpsTenths;
    bool orientationKnown;
    CameraVideoInfo() : width(0), height(0), frames(0), fpsTenths(0), orientationKnown(false) {}
};
// Copy a native camera result to the reserved staging file. Unsupported
// matrices are preserved verbatim. The firmware's source is read-only.
bool saveCameraVideo(FILE *source, unsigned size, const char *destination, bool rotate,
                     CameraVideoInfo &info);
} // namespace tmm
#endif
