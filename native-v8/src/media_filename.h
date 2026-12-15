#ifndef TMM_NATIVE_MEDIA_FILENAME_H
#define TMM_NATIVE_MEDIA_FILENAME_H
#include <string>
namespace tmm {
inline bool validMediaSuffix(const std::string &suffix) {
    return suffix.size() >= 2 && suffix.size() <= 13 && suffix[0] == '.' &&
           suffix.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", 1)
               == std::string::npos;
}
} // namespace tmm
#endif
