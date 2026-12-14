#include "window.h"
#include "storage.h"
#include "ui_settings.h"
#include "ui_language.h"
#include "ui_files.h"
#include "ui_links.h"
#include <ZKeyDef.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdio.h>
#include <time.h>
#include <algorithm>
namespace tmm {
static QString u(const char *s) {
    return uiText(s);
}
static QString u(const std::string &s) {
    return QString::fromUtf8(s.c_str());
}
static unsigned mediaKind(const std::string &path) {
    QString lower = u(path).lower();
    if (lower.right(4) == ".jpg" || lower.right(5) == ".jpeg" || lower.right(4) == ".png" ||
        lower.right(4) == ".gif" || lower.right(4) == ".bmp")
        return 1;
    if (lower.right(4) == ".3gp" || lower.right(4) == ".mp4" || lower.right(4) == ".3g2" ||
        lower.right(4) == ".avi" || lower.right(4) == ".mov")
        return 2;
    return 4;
}
static std::string captureFile(const Storage &storage, unsigned kind) {
    static unsigned serial;
    char suffix[80];
    snprintf(suffix, sizeof(suffix), "/capture-%lu-%u%s", (unsigned long)time(0), ++serial,
             kind == 1   ? ".jpg"
             : kind == 2 ? ".3gp"
                         : ".amr");
    return storage.accountDir() + suffix;
}
void Window::beginCapture(unsigned kind, uint32_t target) {
    if (!target) {
        info(u("Не выбран чат"));
        return;
    }
    if (capture_.busy() || outgoingRequest_) {
        info(u("Завершите текущую запись"));
        return;
    }
    discardAttachment();
    captureUin_ = target;
    captureKind_ = kind;
    capture_.setProfile(u(settingValue(settings_, "camera_size")),
                        u(settingValue(settings_, "camera_encoding")));
    capture_.setVoiceBitrate(settingNumber(settings_, "voice_kbps10")
                                 ? settingNumber(settings_, "voice_kbps10") * 100
                                 : 6700);
    if (kind == 3) {
        View recorder(View::Recording, u("Записать голосовое"));
        recorder.context = "recording-idle";
        recorder.uin = target;
        recorder.status = u("Записать голосовое");
        recorder.details = u("Нажмите «выбор» — запись");
        notice_ = QString::null;
        push(recorder);
        return;
    }
    const std::string path = captureFile(*storage_, kind);
    platform_.stopNotificationSound();
    player_.stop();
    if (kind == 1)
        capture_.capturePhoto(u(path));
    else {
        const bool cover = settingFlag(settings_, "circle_cover");
        const std::string size = settingValue(settings_, "circle_size");
        capture_.recordVideo(u(path), 30, cover, size == "320x240");
        if (!capture_.coverStatus().isEmpty())
            note(std::string(capture_.coverStatus().utf8()));
    }
    resume();
}
void Window::startVoiceRecording() {
    if (view().kind != View::Recording || capture_.busy() || outgoingRequest_)
        return;
    view().context = "recording";
    view().status = u("Идёт запись...");
    view().details = u("Нажмите «выбор» — стоп");
    platform_.stopNotificationSound();
    player_.stop();
    capture_.recordVoice(u(captureFile(*storage_, 3)), 60);
    update();
}
void Window::playerMenu() {
    // The Java Canvas exposes "Дальше" directly, not another player menu.
    if (view().context == "player-video" && view().directory != "outgoing-preview" &&
        !videoToken_.empty())
        nextVideo();
}
bool Window::mediaKey(int code) {
    const bool fire = code == KEYCODE_CENTER_SELECT || code == Key_Enter || code == KEYCODE_5;
    if (view().kind == View::AttachmentReview) {
        if (closed_ || !isVisible() || locked_)
            return true;
        if (code == KEYCODE_UP || code == KEYCODE_DOWN)
            return false; // standard list navigation
        if (fire || code == KEYCODE_RSK)
            activateSelected();
        else if (code == KEYCODE_LSK || code == KEYCODE_CLEAR)
            back();
        return true;
    }
    if (view().kind == View::Recording) {
        if (fire) {
            if (capture_.busy() && view().context != "recording-stopping") {
                view().context = "recording-stopping";
                view().details = u("Сохраняю запись...");
                capture_.stop();
                update();
            } else if (!capture_.busy())
                startVoiceRecording();
        } else if (code == KEYCODE_LSK || code == KEYCODE_RSK || code == KEYCODE_CLEAR)
            back();
        return true;
    }
    if (view().kind == View::Transfer) {
        const bool outgoing =
            view().directory.find("upload") == 0 || view().context == "voice-sent";
        if (view().context == "transfer-failed" && fire && !capturePath_.empty())
            upload(capturePath_, captureKind_, captureUin_);
        else if (code == KEYCODE_LSK || code == KEYCODE_RSK || code == KEYCODE_CLEAR ||
                 (!outgoing && (code == KEYCODE_0 || fire))) {
            back();
            if (outgoing)
                discardAttachment();
        }
        return true;
    }
    if (view().kind != View::Player)
        return false;
    const bool voice = view().context == "player-voice";
    if (code == KEYCODE_LSK || code == KEYCODE_CLEAR || code == KEYCODE_0) {
        back();
        return true;
    }
    if (voice) {
        if (fire) {
            if (view().more || !player_.active())
                play(playPath_, true);
            else if (player_.pause(!paused_))
                paused_ = !paused_;
        } else if (code == KEYCODE_LEFT || code == KEYCODE_4) {
            if (view().more || !player_.active())
                play(playPath_, true);
            else {
                player_.seek(0);
                if (paused_ && player_.pause(false))
                    paused_ = false;
            }
        } else if (code == KEYCODE_RSK)
            back();
    } else {
        if (code == KEYCODE_SIDE_UP || code == KEYCODE_SIDE_DOWN) {
            // Match the seven steps plus mute used by the Motorola engine.
            const int volume = std::max(0, std::min(100, settings_.getInt("player_volume", 70)));
            const int level = (volume * 7 + 50) / 100;
            const int next = std::max(0, std::min(7, level + (code == KEYCODE_SIDE_UP ? 1 : -1)));
            if (next != level) {
                const int percent = (next * 100 + 3) / 7;
                player_.setVolume(percent);
                settings_.setInt("player_volume", percent);
            }
        } else if (code == KEYCODE_LEFT || code == KEYCODE_4 || code == KEYCODE_RIGHT ||
                   code == KEYCODE_6) {
            const bool forward = code == KEYCODE_RIGHT || code == KEYCODE_6;
            if (playDuration_) {
                const unsigned pos = std::min(playPosition_, playDuration_);
                // V8 seeks inside the last half-second can finish the clip immediately.
                const unsigned last = playDuration_ > 500 ? playDuration_ - 500 : playDuration_ - 1;
                if (forward && pos >= last)
                    return true;
                const unsigned target =
                    forward ? pos + std::min(10000U, last - pos) : pos - std::min(10000U, pos);
                if (target != pos && player_.seek(target))
                    playPosition_ = target;
            }
        } else if (fire)
            back();
        else if (code == KEYCODE_3 || code == KEYCODE_RSK)
            playerMenu();
    }
    update();
    return true;
}
bool Window::activateMedia(const Row &chosen) {
    Row r = chosen;
    std::string action = r.action;
    uint32_t id = r.uin ? r.uin : view().uin;
    if (action == "photo") {
        const MessageRecord *m = selectedMessage();
        if (m && m->kind == 1 && m->token.size() > 16) {
            View album(View::Choice, u("Показать фото"));
            album.context = "photo-album";
            album.uin = m->uin;
            album.messages.push_back(
                *m); // pin the post while live chat updates can move the cursor
            unsigned count = m->token.size() / 16;
            for (unsigned i = 0; i < count; ++i)
                album.rows.push_back(
                    Row(u("Фото") + " " + QString::number(i + 1) + "/" + QString::number(count),
                        "album-photo", m->uin, i));
            push(album);
        } else
            requestMedia(1);
        return true;
    }
    if (action == "album-photo") {
        requestMedia(1, r.value);
        return true;
    }
    if (action == "video-menu") {
        const MessageRecord *m = selectedMessage();
        if (!m)
            return true;
        View choices(View::Choice, u("Смотреть видео"));
        choices.context = "video-choice";
        choices.uin = m->uin;
        if (!m->token.empty())
            choices.rows.push_back(Row(u("Смотреть"), "video", m->uin));
        if (!m->url.empty())
            choices.rows.push_back(Row(u("Смотреть в браузере"), "video-browser", m->uin));
        if (!choices.rows.empty())
            push(choices);
        return true;
    }
    if (action == "video" || action == "voice" || action == "file") {
        if (view().context == "video-choice")
            back();
        requestMedia(action == "video" ? 2 : action == "voice" ? 3 : 4);
        return true;
    }
    if (action == "video-browser" || action == "audio-browser") {
        const MessageRecord *message = selectedMessage();
        std::string url = message ? message->url : "";
        if (view().context == "video-choice")
            back();
        if (!url.empty())
            openUrl(url);
        return true;
    }
    if (action == "urls") {
        const MessageRecord *m = selectedMessage();
        if (!m)
            return true;
        const std::vector<std::string> links = javaMessageUrls(m->text);
        if (links.size() == 1)
            openUrl(links[0]);
        else if (!links.empty()) {
            View urls(View::Choice, u("Открыть ссылку"));
            urls.context = "url-choice";
            for (size_t i = 0; i < links.size(); ++i)
                urls.rows.push_back(Row(u(links[i]), "url:" + links[i]));
            push(urls);
        }
        return true;
    }
    if (action.compare(0, 4, "url:") == 0) {
        const std::string url = action.substr(4);
        if (view().context == "url-choice")
            back();
        openUrl(url);
        return true;
    }
    if (action == "capture-photo" || action == "capture-voice" || action == "capture-video") {
        beginCapture(action == "capture-photo" ? 1 : action == "capture-video" ? 2 : 3, id);
        return true;
    }
    if (action == "upload-file" || action == "upload-media" || action == "attachments" ||
        action == "pick-photo" || action == "pick-video" || action == "pick-voice") {
        if (capture_.busy() || outgoingRequest_) {
            info(u("Отправка уже идёт"));
            return true;
        }
        discardAttachment();
        pickUin_ = id;
        pickKind_ = action == "upload-file" ? 4 : 5;
        files("", "upload");
        return true;
    }
    if (action.compare(0, 10, "directory:") == 0 || action == "directory") {
        view().directory = action == "directory" ? std::string(r.text.utf8()) : action.substr(10);
        loadFiles();
        return true;
    }
    if (action == "file-select") {
        std::string path =
            view().directory + (view().directory == "/" ? "" : "/") + std::string(r.text.utf8());
        if (view().context == "upload") {
            const unsigned kind = pickKind_ == 5 ? mediaKind(path) : 4;
            const uint32_t target = pickUin_;
            back();
            reviewAttachment(path, kind, target, false);
        }
        return true;
    }
    if (action == "record-stop") {
        capture_.stop();
        return true;
    }
    if (action == "record-cancel" || action == "transfer-cancel") {
        const bool outgoing = view().directory.find("upload") == 0;
        back();
        if (outgoing)
            discardAttachment();
        return true;
    }
    if (action == "player-next") {
        nextVideo();
        return true;
    }
    if (action == "circle-preview" || action == "circle-send") {
        if (view().kind != View::AttachmentReview || !captureOwned_ || captureKind_ != 2 ||
            capturePath_.empty() || id != captureUin_ || view().uin != captureUin_ ||
            closed_ || locked_ || !isVisible() || outgoingRequest_)
            return true;
        if (action == "circle-preview")
            previewAttachment();
        else
            upload(capturePath_, captureKind_, captureUin_);
        return true;
    }
    // Old hotkeys cannot confirm a newly recorded video.
    if (action == "capture-send" || action == "attachment-pending") {
        if (!capturePath_.empty() && !(captureOwned_ && captureKind_ == 2))
            upload(capturePath_, captureKind_, captureUin_);
        return true;
    }
    return false;
}
} // namespace tmm
