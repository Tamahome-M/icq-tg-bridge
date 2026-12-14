#ifndef TMM_NATIVE_CAPTURE_MEDIA_H
#define TMM_NATIVE_CAPTURE_MEDIA_H
namespace tmm {
// Bounded metadata reader; no decoder or audio device is opened. Returns zero
// for malformed, unsupported or excessively large files.
unsigned captureDuration(const char *path);
// Only for the camera's private staged 3GP. With rotate=false this just
// reads encoded dimensions (falling back to the track's presentation size).
// No encoded frames or audio are rewritten.
bool orientCapturedVideo(const char *path, bool rotate, unsigned &width, unsigned &height);
} // namespace tmm
#endif
