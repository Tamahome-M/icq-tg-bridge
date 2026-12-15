#include "window.h"
#include "capture_media.h"
#include "phone_number.h"
#include "storage.h"
#include "chat_history.h"
#include "roster_order.h"
#include "chat_layout.h"
#include "ui_settings.h"
#include "ui_files.h"
#include "ui_language.h"
#include "ui_links.h"
#include <ZMultiLineEdit.h>
#include <qapplication.h>
#include <qimage.h>
#include <qevent.h>
#include <sys/stat.h>
#include <time.h>
#include <stdio.h>
#include <unistd.h>
#include <stdlib.h>
#include <algorithm>
namespace tmm {
static QString u(const char *s) {
    return uiText(s);
}
static QString u(const std::string &s) {
    return QString::fromUtf8(s.c_str());
}
static void replaceText(QString &text, const char *from, const QString &to) {
    int at = 0;
    QString source = QString::fromLatin1(from);
    while ((at = text.find(source, at)) >= 0) {
        text.replace(at, source.length(), to);
        at += to.length();
    }
}
static unsigned long now() {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (unsigned long)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}
static std::string num(unsigned n) {
    char b[32];
    snprintf(b, sizeof(b), "%u", n);
    return b;
}
static bool online(uint32_t s) {
    return s != 0xffffffffU && !(s & 0x100);
}
bool Window::selectScope() {
    capture_.cancel();
    player_.stop();
    mediaCache_.setDirectory("");
    if (!managedMediaPath_.empty()) {
        unlink(managedMediaPath_.c_str());
        managedMediaPath_.clear();
    }
    outgoingRequest_ = 0;
    discardAttachment(true);
    recoveredCircles_.clear();
    loadedMediaReady_ = false;
    receivedDeferred_ = false;
    openChatOrder_.clear();
    infoAvatar_ = QPixmap();
    infoAvatarUin_ = 0;
    savedMediaPurpose_.clear();
    playPath_.clear();
    receivedPath_.clear();
    receivedName_.clear();
    pickUin_ = captureUin_ = 0;
    pending_.clear();
    pendingUin_.clear();
    mediaRequests_.clear();
    quoteId_.clear();
    quoteText_.clear();
    quoteUin_ = 0;
    contacts_.clear();
    rosterContacts_.clear();
    collapsed_.clear();
    chats_.clear();
    typingPeers_.clear();
    quiet_.clear();
    videoToken_.clear();
    videoUin_ = videoSegment_ = 0;
    picture_ = QPixmap();
    std::string e;
    std::string account = settingValue(settings_, "uin");
    const SettingField *f = settingField("uin");
    bool valid = f && validateSetting(*f, account, e);
    uint32_t accountUin = valid && !account.empty() ? (uint32_t)strtoul(account.c_str(), 0, 10) : 0;
    if (!storage_->setAccount(settingValue(settings_, "host"), settingNumber(settings_, "port"),
                              accountUin, e)) {
        if (!valid || (!account.empty() && !accountUin))
            info(u("Некорректный UIN"));
        else if (!account.empty())
            info(u(e));
        return false;
    }
    mediaCache_.setDirectory(storage_->accountDir() + "/cache");
    storage_->recoverCircles(recoveredCircles_, hasCompleteCameraVideo);
    storage_->loadRoster(contacts_);
    for (size_t i = 0; i < contacts_.size(); ++i)
        contacts_[i].status = 0xffffffffU;
    quiet_ = storage_->quietChats();
    return true;
}
void Window::connectClient() {
    std::string account = settingValue(settings_, "uin");
    std::string accountError;
    const SettingField *accountField = settingField("uin");
    if (account.empty() || !accountField ||
        !validateSetting(*accountField, account, accountError) ||
        settingValue(settings_, "password").empty()) {
        info(u("Заполните UIN и пароль в настройках"));
        showSettings("account");
        return;
    }
    if (connectionState_ == Event::Connecting || connectionState_ == Event::Reconnecting ||
        connectionState_ == Event::Online)
        return;
    if (!validateNetworkSettings(settings_, accountError)) {
        showSettings("network");
        showText(u("Ошибка подключения"), u(accountError.c_str()));
        return;
    }
    if (storage_->accountDir().empty() && !selectScope())
        return;
    manualDisconnect_ = false;
    connectionErrorShown_ = false;
    connectionProgress_ = 0;
    connectionStage_ = u("Подготовка сети");
    ClientConfig cfg = clientSettings(settings_, storage_->accountDir() + "/cache", quiet_);
    fprintf(stderr, "Connection: starting worker (%s network, ping interval %u s, miss limit %u)\n",
            cfg.network.c_str(), cfg.pingSeconds, cfg.missedPings);
    fflush(stderr);
    client_.configure(cfg);
    client_.start();
    generation_ = client_.sessionGeneration();
    connectionState_ = Event::Connecting;
    updateSystemStatusIcon();
    note("Подключение к " + cfg.host);
    notice_ = QString::null;
    update();
}
void Window::disconnectClient() {
    manualDisconnect_ = true;
    typingPeers_.clear();
    client_.stop();
    generation_ = 0;
    retireTransfers();
    pending_.clear();
    pendingUin_.clear();
    mediaRequests_.clear();
    for (size_t i = 0; i < stack_.size(); ++i)
        stack_[i].request = 0;
    connectionState_ = Event::Disconnected;
    // The worker's final State event belongs to the retired generation and
    // is deliberately ignored. Apply its presence reset synchronously here.
    for (size_t i = 0; i < contacts_.size(); ++i)
        contacts_[i].status = 0xffffffffU;
    resetServerHistory();
    updateSystemStatusIcon();
    note("Отключено вручную");
    update();
}
bool Window::send(Command c) {
    if (!c.requestId)
        c.requestId = client_.nextRequestId();
    if (!client_.submit(c)) {
        pending_.erase(c.requestId);
        pendingUin_.erase(c.requestId);
        mediaRequests_.erase(c.requestId);
        info(u("Нет соединения или очередь запросов заполнена"));
        return false;
    }
    if (c.type != Command::Typing && c.type != Command::CancelRequest &&
        pending_.find(c.requestId) == pending_.end())
        pending_[c.requestId] = "command";
    return true;
}
void Window::eventsReady() {
    std::vector<Event> events;
    client_.drainEvents(events);
    const bool nested = drainingEvents_;
    drainingEvents_ = true;
    for (size_t i = 0; i < events.size(); ++i)
        if (events[i].generation == generation_)
            consume(events[i]);
        else if (events[i].type == Event::Media && !events[i].path.empty())
            unlink(events[i].path.c_str());
    drainingEvents_ = nested;
    flushRoster();
}
void Window::rosterChanged() {
    rosterDirty_ = true;
    flushRoster();
}
void Window::flushRoster() {
    if (rosterDirty_ && !drainingEvents_ && !closed_ && isVisible() && !stack_.empty() &&
        view().kind == View::Roster)
        rebuildRoster();
}
void Window::consume(const Event &e) {
    if (consumeJavaMenu(e))
        return;
    if (e.type == Event::State) {
        unsigned before = connectionState_;
        connectionState_ = e.state;
        if (before == Event::Connecting || before == Event::Reconnecting)
            markVisibleChatRead();
        updateSystemStatusIcon();
        if (e.state == Event::Online) {
            connectionErrorShown_ = false;
            if (before != Event::Online)
                collapsed_.clear();
            if (view().kind == View::Chat)
                requestLastMessage(view().uin);
        }
        note(e.text);
        if (e.state == Event::Disconnected || e.state == Event::Reconnecting) {
            typingPeers_.clear();
            resetServerHistory();
            retireTransfers();
            if (e.state == Event::Reconnecting) {
                connectionProgress_ = 0;
                connectionStage_ = u(e.text.empty() ? "Повторное подключение…" : e.text);
            }
            pending_.clear();
            pendingUin_.clear();
            mediaRequests_.clear();
            for (size_t i = 0; i < stack_.size(); ++i) {
                View &v = stack_[i];
                if (v.context == "phonebook" && v.request && v.rows.size() == 1 &&
                    v.rows[0].action.empty())
                    v.rows[0] = Row(u("Повторить"), "phone-page", 0, v.offset);
                v.request = 0;
            }
            for (size_t i = 0; i < contacts_.size(); ++i)
                contacts_[i].status = 0xffffffffU;
            if (before == Event::Online && !manualDisconnect_ && !silent_ && !player_.active() &&
                !capture_.busy() && settingFlag(settings_, "disconnect_sound"))
                platform_.notifyDisconnected(settingNumber(settings_, "disconnect_volume"));
        }
        if (view().kind == View::Roster)
            rosterChanged();
        update();
        return;
    }
    if (e.type == Event::Roster) {
        bool stoppedTyping = false;
        typedef std::map<uint32_t, size_t> Positions;
        Positions groups;
        rosterContacts_.clear();
        for (size_t i = 0; i < contacts_.size(); ++i) {
            ContactRecord &c = contacts_[i];
            if (c.type == 1)
                groups.insert(std::make_pair(c.groupId, i));
            else if (c.type == 0)
                rosterContacts_.insert(std::make_pair(c.uin, i));
            if (e.flag) {
                c.inRoster = false;
                c.deleted = true;
                c.privacy = 0;
                c.status = 0xffffffffU;
            }
        }
        for (size_t i = 0; i < e.contacts.size(); ++i) {
            const ContactRecord &r = e.contacts[i];
            if (r.type == 2 || r.type == 3 || r.type == 14) {
                Positions::const_iterator peer = rosterContacts_.find(r.uin);
                if (peer != rosterContacts_.end()) {
                    unsigned mask = r.type == 2 ? 1 : r.type == 3 ? 2 : 4;
                    if (r.deleted)
                        contacts_[peer->second].privacy &= ~mask;
                    else
                        contacts_[peer->second].privacy |= mask;
                }
                continue;
            }
            if (r.type != 0 && r.type != 1)
                continue;
            Positions &positions = r.type == 1 ? groups : rosterContacts_;
            const uint32_t key = r.type == 1 ? r.groupId : r.uin;
            Positions::const_iterator at = positions.find(key);
            if (at == positions.end()) {
                if (!r.deleted) {
                    positions[key] = contacts_.size();
                    contacts_.push_back(r);
                }
            } else {
                ContactRecord &c = contacts_[at->second];
                if (r.deleted) {
                    c.deleted = true;
                    c.inRoster = false;
                } else {
                    unsigned privacy = c.privacy;
                    uint32_t status = c.status;
                    c = r;
                    c.privacy = privacy;
                    c.status = status;
                }
            }
        }
        for (size_t i = 0; i < contacts_.size(); ++i) {
            ContactRecord &c = contacts_[i];
            if (c.type == 0) {
                if (c.deleted && typingPeers_.erase(c.uin))
                    stoppedTyping = true;
                Positions::const_iterator group = groups.find(c.groupId);
                if (group != groups.end())
                    c.group = contacts_[group->second].name;
            }
        }
        std::string error;
        if (!storage_->saveRoster(contacts_, error))
            note(error);
        if (view().kind == View::Roster)
            rosterChanged();
        else if (stoppedTyping)
            update();
        return;
    }
    if (e.type == Event::Presence) {
        const bool stoppedTyping = !online(e.status) && typingPeers_.erase(e.uin);
        ContactRecord *c = contact(e.uin);
        const bool changed = c && (c->status != e.status ||
            (!e.contacts.empty() && c->avatarHash != e.contacts[0].avatarHash));
        if (changed) {
            c->status = e.status;
            if (!e.contacts.empty())
                c->avatarHash = e.contacts[0].avatarHash;
        }
        if (changed && view().kind == View::Roster)
            rosterChanged();
        else if (stoppedTyping)
            update();
        return;
    }
    if (e.type == Event::Message) {
        if (e.requestId) {
            pending_.erase(e.requestId);
            pendingUin_.erase(e.requestId);
            mediaRequests_.erase(e.requestId);
        }
        for (size_t i = 0; i < e.messages.size(); ++i)
            incoming(e.messages[i]);
        return;
    }
    if (e.type == Event::Receipt) {
        bool iconChanged = false;
        std::map<uint32_t, ChatState>::iterator chat = chats_.find(e.uin);
        if (chat != chats_.end()) {
            for (size_t j = 0; j < chat->second.messages.size(); ++j) {
                MessageRecord &m = chat->second.messages[j];
                if (m.cookie == e.cookie && m.outgoing) {
                    if (m.delivery < e.delivery) {
                        m.delivery = e.delivery;
                        iconChanged = true;
                    }
                    if (!e.nativeId.empty())
                        m.nativeId = e.nativeId;
                }
            }
        }
        std::string error;
        if (e.uin && !storage_->updateReceipt(e.uin, e.cookie, e.delivery, e.nativeId, error))
            note(error);
        if (iconChanged && view().kind == View::Chat && view().uin == e.uin &&
            settingFlag(settings_, "show_receipts"))
            QWidget::update();
        return;
    }
    if (e.type == Event::Typing) {
        if (!e.flag) {
            if (typingPeers_.erase(e.uin))
                update();
            return;
        }
        const std::string typingMode = settingValue(settings_, "typing_sound");
        if (!e.uin || typingMode.empty() || (!contact(e.uin) && chats_.find(e.uin) == chats_.end()))
            return;
        // A bridge may send one START for a whole composition, or repeat it.
        if (!typingPeers_.insert(e.uin).second)
            return;
        if (std::find(quiet_.begin(), quiet_.end(), e.uin) == quiet_.end() && !silent_ &&
            now() - startedAt_ > 60000 && typingMode != "display" && !player_.active() &&
            !capture_.busy())
            platform_.notifyMessage(u(typingMode == "tone" ? "tone" : "sounds/" + typingMode),
                                    settingNumber(settings_, "typing_volume"), 0);
        update();
        return;
    }
    if (e.type == Event::History) {
        std::map<uint32_t, std::string>::iterator pending = pending_.find(e.requestId);
        if (pending == pending_.end())
            return;
        if (pending->second == "chat-history") {
            const uint32_t id = pendingUin_[e.requestId];
            std::map<uint32_t, ChatState>::iterator found = chats_.find(id);
            if (found != chats_.end() && found->second.historyRequest == e.requestId) {
                ChatState &chat = found->second;
                HistoryMerge merge =
                    mergeChatHistory(chat.messages, e.messages, chat.historyBoundary);
                chat.historyRequest = 0;
                chat.historyOffset = e.offset;
                chat.historyStarted = true;
                chat.historyLoaded = chat.historyLoaded || !e.messages.empty();
                chat.historyMore = e.more;
                chat.historyBoundary = merge.firstPage;
                chat.stamp = now();
                const unsigned trim = chat.messages.size() > 200 ? chat.messages.size() - 200 : 0;
                if (trim)
                    chat.messages.erase(chat.messages.begin(), chat.messages.begin() + trim);
                chat.historyBoundary =
                    chat.historyBoundary > trim ? chat.historyBoundary - trim : 0;
                if (chat.messages.size() == 200)
                    chat.historyMore = false;
                for (size_t i = 0; i < stack_.size(); ++i) {
                    View &target = stack_[i];
                    if (target.kind != View::Chat || target.uin != id)
                        continue;
                    if (target.selected >= 0 &&
                        unsigned(target.selected) < merge.oldPositions.size())
                        target.selected =
                            std::max(0, int(merge.oldPositions[target.selected]) - int(trim));
                    else
                        target.selected = std::max(0, int(chat.messages.size()) - 1);
                    if (target.top >= 0 && unsigned(target.top) < merge.oldPositions.size())
                        target.top = std::max(0, int(merge.oldPositions[target.top]) - int(trim));
                    rebuildChat(target, false);
                }
                if (view().kind == View::Chat && view().uin == id)
                    info(u(e.messages.empty() ? "Сообщений нет" : "История добавлена в чат"));
            }
        } else if (pending->second == "history") {
            // Local/legacy discussion views retain their existing viewer.
            for (size_t v = 0; v < stack_.size(); ++v) {
                if (stack_[v].request != e.requestId)
                    continue;
                View &target = stack_[v];
                target.request = 0;
                target.more = e.more;
                target.offset = e.offset;
                target.messages.insert(target.messages.begin(), e.messages.begin(),
                                       e.messages.end());
                if (target.messages.size() > 200)
                    target.messages.resize(200);
                showHistory(target);
            }
        }
        if (pending_[e.requestId] == "last") {
            std::map<uint32_t, ChatState>::iterator chat = chats_.find(e.uin);
            // A preload is conversation context, never a new unread delivery.
            // A live message may already have filled the chat while it loaded.
            if (chat != chats_.end() && chat->second.loaded && chat->second.messages.empty() &&
                !e.messages.empty()) {
                MessageRecord message = e.messages.back();
                message.uin = e.uin;
                message.silent = true;
                chat->second.messages.push_back(message);
                chat->second.stamp = now();
                std::string error;
                if (!storage_->appendHistory(e.uin, message, error))
                    note(error);
                if (view().kind == View::Chat && view().uin == e.uin)
                    rebuildChat();
            }
        }
        const uint32_t target = pendingUin_[e.requestId];
        const bool queued = pending->second == "last" && chats_.find(target) != chats_.end() &&
                            chats_[target].historyQueued;
        pending_.erase(e.requestId);
        pendingUin_.erase(e.requestId);
        mediaRequests_.erase(e.requestId);
        if (queued) {
            chats_[target].historyQueued = false;
            requestChatHistory(target);
        }
        update();
        return;
    }
    if (e.type == Event::Phonebook) {
        showPhonebook(e);
        pending_.erase(e.requestId);
        return;
    }
    if (e.type == Event::Chats) {
        showResults(e);
        pending_.erase(e.requestId);
        return;
    }
    if (e.type == Event::ContactInfo) {
        if (!e.contacts.empty()) {
            for (size_t i = 0; i < e.contacts.size(); ++i) {
                ContactRecord *c = contact(e.contacts[i].uin);
                if (c) {
                    if (!e.contacts[i].name.empty())
                        c->name = e.contacts[i].name;
                } else
                    contacts_.push_back(e.contacts[i]);
            }
        }
        if (pending_[e.requestId] == "info")
            showInfo(e);
        pending_.erase(e.requestId);
        pendingUin_.erase(e.requestId);
        mediaRequests_.erase(e.requestId);
        if (view().kind == View::Roster)
            rosterChanged();
        return;
    }
    if (e.type == Event::Progress) {
        if (!e.requestId) {
            connectionProgress_ =
                e.total ? (unsigned)std::min<uint64_t>(100, e.bytes * 100 / e.total) : 0;
            connectionStage_ = u(e.text);
            update();
            return;
        }
        if (pending_.find(e.requestId) == pending_.end())
            return;
        for (size_t i = 0; i < stack_.size(); ++i) {
            View &target = stack_[i];
            if (target.context != "transfer" || target.request != e.requestId)
                continue;
            target.bytes = e.bytes;
            target.total = e.total;
            bool sending = pending_[e.requestId] == "upload";
            target.status =
                u(sending && e.total && e.bytes >= e.total ? "Ожидание подтверждения моста…"
                  : sending                                ? "Передача файла…"
                                                           : "Получение файла…");
            if (!sending && !e.text.empty())
                target.status = u(e.text);
            if (!e.filename.empty())
                target.details =
                    u(sending ? "Кому: " : "Чат: ") + name(target.uin) + "\n" + u(e.filename);
        }
        update();
        return;
    }
    if (e.type == Event::Media) {
        if (pending_.find(e.requestId) != pending_.end() &&
            pending_[e.requestId] == "info-avatar") {
            bool relevant = false;
            for (size_t i = 0; i < stack_.size(); ++i)
                relevant =
                    relevant || (stack_[i].context == "contact-info" && stack_[i].uin == e.uin);
            if (relevant) {
                QImage image;
                unsigned width = 0, height = 0;
                std::string error;
                if (imageDimensions(e.path, width, height, error) && width <= 256 &&
                    height <= 256 && image.load(u(e.path))) {
                    infoAvatar_.convertFromImage(image);
                    infoAvatarUin_ = e.uin;
                    for (size_t i = 0; i < stack_.size(); ++i)
                        if (stack_[i].context == "contact-info" && stack_[i].uin == e.uin) {
                            View &info = stack_[i];
                            if (info.rows.empty() || info.rows[0].action != "info-avatar-view") {
                                info.rows.insert(info.rows.begin(),
                                                 Row(QString::null, "info-avatar-view", e.uin));
                                ++info.selected;
                            }
                        }
                }
            }
            const std::string prefix = storage_->accountDir() + "/cache/";
            if (e.path.compare(0, prefix.size(), prefix) == 0)
                unlink(e.path.c_str());
            pending_.erase(e.requestId);
            pendingUin_.erase(e.requestId);
            mediaRequests_.erase(e.requestId);
            update();
            return;
        }
        if (pending_.find(e.requestId) != pending_.end()) {
            removeTransfer(e.requestId);
            showMedia(e);
            pending_.erase(e.requestId);
            pendingUin_.erase(e.requestId);
            mediaRequests_.erase(e.requestId);
        } else if (!e.path.empty())
            unlink(e.path.c_str());
        return;
    }
    if (e.type == Event::QuoteResult || e.type == Event::CommandResult) {
        if (e.requestId && pending_.find(e.requestId) == pending_.end())
            return; // A cancelled/previous session ACK must not report success.
        bool outgoing = e.requestId && e.requestId == outgoingRequest_;
        pending_.erase(e.requestId);
        pendingUin_.erase(e.requestId);
        mediaRequests_.erase(e.requestId);
        QString message =
            u(e.text.empty() ? (e.flag ? "Готово" : "Операция не выполнена") : e.text);
        if (outgoing) {
            completeAttachment(e.flag, message);
            return;
        }
        removeTransfer(e.requestId);
        for (size_t i = 0; i < stack_.size(); ++i)
            if (stack_[i].request == e.requestId)
                stack_[i].request = 0;
        info(message);
        return;
    }
    if (e.type == Event::Error) {
        if (e.requestId && pending_.find(e.requestId) == pending_.end())
            return;
        if (e.requestId && pending_[e.requestId] == "phonebook") {
            for (size_t i = 0; i < stack_.size(); ++i) {
                View &book = stack_[i];
                if (book.context == "phonebook" && book.request == e.requestId &&
                    book.rows.size() == 1 && book.rows[0].action.empty()) {
                    book.rows.clear();
                    book.rows.push_back(Row(u(e.text)));
                    book.rows.push_back(Row(u("Повторить"), "phone-page", 0, book.offset));
                    book.selected = 1;
                }
            }
        }
        if (e.requestId && pending_[e.requestId] == "last") {
            std::map<uint32_t, ChatState>::iterator chat = chats_.find(pendingUin_[e.requestId]);
            if (chat != chats_.end())
                chat->second.historyQueued = false;
        }
        if (e.requestId && pending_[e.requestId] == "chat-history") {
            std::map<uint32_t, ChatState>::iterator chat = chats_.find(pendingUin_[e.requestId]);
            if (chat != chats_.end() && chat->second.historyRequest == e.requestId)
                chat->second.historyRequest = 0;
        }
        if (e.requestId && e.requestId == outgoingRequest_) {
            pending_.erase(e.requestId);
            pendingUin_.erase(e.requestId);
            mediaRequests_.erase(e.requestId);
            note(e.text);
            completeAttachment(false, u(e.text));
            return;
        }
        bool mediaFailure = false;
        for (size_t i = 0; i < stack_.size(); ++i)
            if (stack_[i].kind == View::Transfer && stack_[i].request == e.requestId) {
                View &failed = stack_[i];
                failed.request = 0;
                failed.context = "media-error";
                failed.status = u(failed.directory == "photo"   ? "Фото недоступно"
                                  : failed.directory == "voice" ? "Голосовое недоступно"
                                  : failed.directory == "video" && videoSegment_
                                      ? "Дальше нечего: ролик кончился"
                                      : "Вложение недоступно");
                failed.details = u(e.text);
                mediaFailure = true;
            }
        if (mediaFailure) {
            pending_.erase(e.requestId);
            pendingUin_.erase(e.requestId);
            mediaRequests_.erase(e.requestId);
            note(e.text);
            update();
            return;
        }
        removeTransfer(e.requestId);
        note(e.text);
        for (size_t i = 0; i < stack_.size(); ++i)
            if (stack_[i].request == e.requestId)
                stack_[i].request = 0;
        pending_.erase(e.requestId);
        pendingUin_.erase(e.requestId);
        mediaRequests_.erase(e.requestId);
        if (!e.requestId) {
            fprintf(stderr, "Connection error: %s\n", e.text.c_str());
            fflush(stderr);
            if (!connectionErrorShown_ && (connectionState_ == Event::Connecting ||
                                           connectionState_ == Event::Reconnecting)) {
                connectionErrorShown_ = true;
                showText(u("Ошибка подключения"), u(e.text));
                view().context = "connection-error";
                notice_ = QString::null;
                return;
            }
            if (view().context == "connection-error") {
                view().rows[0].text = u(e.text);
                update();
                return;
            }
        }
        info(u(e.text));
        return;
    }
}
void Window::incoming(const MessageRecord &m) {
    if (std::find(openChatOrder_.begin(), openChatOrder_.end(), m.uin) == openChatOrder_.end())
        openChatOrder_.push_back(m.uin);
    ChatState &chat = chats_[m.uin];
    chat.stamp = now();
    if (!chat.loaded) {
        storage_->loadHistory(m.uin, chat.messages, settingNumber(settings_, "chat_messages"));
        chat.loaded = true;
    }
    for (size_t i = 0; i < chat.messages.size(); ++i) {
        const MessageRecord &previous = chat.messages[i];
        // A bridge message can be split into multiple ICBMs sharing nativeId.
        // Distinct nonzero cookies are distinct pieces, even for repeated text.
        bool duplicate = m.cookie && previous.cookie
                             ? m.cookie == previous.cookie
                             : !m.nativeId.empty() && previous.nativeId == m.nativeId &&
                                   previous.text == m.text && previous.kind == m.kind &&
                                   previous.token == m.token;
        if (duplicate)
            return;
    }
    if (!m.outgoing)
        typingPeers_.erase(m.uin);
    chat.messages.push_back(m);
    unsigned cap =
        chat.historyLoaded ? 200 : std::max(1, settingNumber(settings_, "chat_messages"));
    const unsigned trim = chat.messages.size() > cap ? chat.messages.size() - cap : 0;
    if (trim) {
        chat.messages.erase(chat.messages.begin(), chat.messages.begin() + trim);
        chat.historyBoundary = chat.historyBoundary > trim ? chat.historyBoundary - trim : 0;
    }
    std::string error;
    if (!storage_->appendHistory(m.uin, m, error))
        note(error);
    if (!contact(m.uin)) {
        ContactRecord c;
        c.uin = m.uin;
        c.name = m.senderName.empty() ? num(m.uin) : m.senderName;
        contacts_.push_back(c);
        Command request(Command::ContactInfo);
        request.uin = m.uin;
        request.requestId = client_.nextRequestId();
        pending_[request.requestId] = "identity";
        send(request);
    }
    for (size_t i = 0; i < stack_.size(); ++i) {
        View &target = stack_[i];
        if (target.kind != View::Chat || target.uin != m.uin)
            continue;
        const bool follow = target.rows.empty() || target.selected >= int(target.rows.size()) - 1;
        if (follow)
            target.selected = std::max(0, int(chat.messages.size()) - 1);
        else
            target.selected = std::max(0, target.selected - int(trim));
        target.top = std::max(0, target.top - int(trim));
        rebuildChat(target, false);
    }
    const bool visible = chatVisible() && view().uin == m.uin;
    if (!m.outgoing && !visible)
        ++chat.unread;
    if (!m.outgoing)
        notify(m);
    if (view().kind == View::Roster)
        rosterChanged();
    if (!m.outgoing && !visible) {
        for (size_t i = 0; i < stack_.size(); ++i)
            if (stack_[i].context == "all-chats")
                refreshAllChats(stack_[i]);
    }
    trimChats();
    update();
}
static QString coverLine(const QString &value, unsigned limit) {
    const QString line = value.simplifyWhiteSpace();
    return line.length() <= limit ? line : line.left(limit - 3) + "...";
}
static QString coverCount(unsigned count) {
    if (count == 1)
        return u("1 новое сообщение");
    unsigned last = count % 10;
    if (count % 100 >= 11 && count % 100 <= 14)
        last = 0;
    const char *label = last == 1 ? "новое сообщение"
                        : last >= 2 && last <= 4 ? "новых сообщения"
                                                 : "новых сообщений";
    return QString::number(count) + " " + u(label);
}
static QString attachmentLabel(const MessageRecord &m) {
    return u(m.kind == 1   ? "[фото]"
             : m.kind == 2 ? "[видео]"
             : m.kind == 3 ? "[голосовое]"
             : m.music     ? "[аудио]"
                           : "[файл]");
}
void Window::notify(const MessageRecord &m) {
    if (m.silent || std::find(quiet_.begin(), quiet_.end(), m.uin) != quiet_.end() || silent_ ||
        now() - startedAt_ < 60000)
        return;
    // Update the card even when a burst shares a single sound/vibration.
    if (closed_ && !capture_.coverActive()) {
        const std::string mode = settingValue(settings_, "external_preview");
        if (mode != "3") {
            // The keypad auto-lock also runs with no PIN. Keep names then,
            // but never show a message or attachment preview while locked.
            const bool named = (mode == "1" || mode == "2") &&
                               (!locked_ || settingValue(settings_, "lock_pin").empty());
            QString body = coverCount(named ? chats_[m.uin].unread : unread());
            if (named) {
                // The V8 envelope layout displays InfoData's body. Its title
                // can be invisible, especially for a one-to-one conversation.
                QString chat = name(m.uin).simplifyWhiteSpace();
                const QString sender = u(m.senderName).simplifyWhiteSpace();
                if ((chat.isEmpty() || chat == QString::number(m.uin)) && !sender.isEmpty())
                    chat = sender;
                if (!chat.isEmpty())
                    body = coverLine(chat, 22) + "\n" + body;
                if (!sender.isEmpty() && sender != chat)
                    body = coverLine(sender, 22) + "\n" + body;
                if (!locked_ && mode == "1") {
                    // Attachment text can include a private bridge link.
                    const QString text = m.kind ? attachmentLabel(m) : coverLine(u(m.text), 64);
                    if (!text.isEmpty())
                        body += "\n" + text;
                }
            }
            platform_.externalText("TeleMotoMax", body);
        }
    }
    unsigned long ms = now();
    if (lastAlert_ && ms - lastAlert_ < 1500)
        return;
    lastAlert_ = ms;
    bool quietProfile = locked_ || closed_;
    std::string sound = settingValue(settings_, quietProfile ? "sound_locked" : "sound_unlocked");
    int volume = settingNumber(settings_, quietProfile ? "volume_locked" : "volume_unlocked");
    // Preserve vibration/unread/external notifications while the user owns
    // audio for playback or recording; a second engine would compete for it.
    if (player_.active() || capture_.busy())
        volume = 0;
    int vibration =
        settingNumber(settings_, quietProfile ? "vibration_locked" : "vibration_unlocked");
    platform_.notifyMessage(sound.empty() ? QString::null
                                          : u(sound == "tone" ? sound : "sounds/" + sound),
                            volume, vibration);
    if (settingFlag(settings_, "ticker") && !locked_) {
        ticker_ = name(m.uin) + ": " + u(m.text);
        tickerUntil_ = ms + 5000;
        scheduleTick();
    }
}
static void appendContactRows(View &view, std::vector<size_t> &indices,
                              const std::vector<ContactRecord> &contacts,
                              const std::map<uint32_t, ChatState> &chats, bool sortByName,
                              bool pinnedUnread = false) {
    sortRosterContacts(indices, contacts, sortByName);
    for (size_t i = 0; i < indices.size(); ++i) {
        const ContactRecord &contact = contacts[indices[i]];
        QString label;
        if (contact.privacy) {
            QString flags;
            if (contact.privacy & 4) flags += "d,";
            if (contact.privacy & 2) flags += "i,";
            if (contact.privacy & 1) flags += "v,";
            if (!flags.isEmpty())
                label = "[" + flags.left(flags.length() - 1) + "] ";
        }
        label += contact.name.empty() ? QString::number(contact.uin) : u(contact.name);
        std::map<uint32_t, ChatState>::const_iterator chat = chats.find(contact.uin);
        unsigned count = chat == chats.end() ? 0 : chat->second.unread;
        Row row(label, "open", contact.uin, count);
        row.rosterIndex = indices[i];
        row.pinnedUnread = pinnedUnread;
        view.rows.push_back(row);
    }
}
struct RosterMembers {
    std::vector<size_t> unread, read;
};
void Window::rebuildRoster() {
    if (stack_.empty() || view().kind != View::Roster)
        return;
    rosterDirty_ = false;
    View &v = view();
    Row old;
    if (v.selected >= 0 && v.selected < (int)v.rows.size())
        old = v.rows[v.selected];
    v.rows.clear();
    typedef std::map<std::string, RosterMembers> Groups;
    Groups groups;
    std::map<std::string, unsigned> total, on, unreadCount;
    std::set<std::string> occupied;
    std::vector<size_t> unreadPeers;
    bool grouped = settingFlag(settings_, "use_groups");
    const bool hideOffline = settingFlag(settings_, "hide_offline");
    const bool hideEmpty = settingFlag(settings_, "hide_empty");
    const bool showDeleted = settingFlag(settings_, "show_deleted");
    const bool sortByName = settingValue(settings_, "sort_by") == "name";
    for (size_t i = 0; i < contacts_.size(); ++i) {
        const ContactRecord &c = contacts_[i];
        if (c.type == 1 && grouped && !c.deleted) {
            std::string path = c.name;
            while (groups.insert(std::make_pair(path, RosterMembers())).second) {
                const size_t slash = path.rfind('/');
                if (slash == std::string::npos)
                    break;
                path.erase(slash);
            }
            continue;
        }
        if (c.type != 0 || !c.uin)
            continue;
        std::map<uint32_t, ChatState>::const_iterator chat = chats_.find(c.uin);
        bool unread = chat != chats_.end() && chat->second.unread;
        if (c.deleted && !showDeleted && !unread)
            continue;
        const bool visible = unread || !hideOffline || online(c.status);
        const bool returningToReadPeer = old.pinnedUnread && old.uin == c.uin && !unread && visible;
        std::string group = grouped ? c.group : "";
        std::string parent = group;
        for (;;) {
            groups[parent];
            if (returningToReadPeer && !parent.empty())
                collapsed_[parent] = false;
            ++total[parent];
            if (unread)
                unreadCount[parent] += chat->second.unread;
            if (visible)
                occupied.insert(parent);
            if (online(c.status))
                ++on[parent];
            size_t slash = parent.find_last_of('/');
            if (slash == std::string::npos)
                break;
            parent = parent.substr(0, slash);
        }
        if (unread) {
            unreadPeers.push_back(i);
            // The root has no heading; its unread contacts are already visible above.
            if (!group.empty())
                groups[group].unread.push_back(i);
        } else if (visible)
            groups[group].read.push_back(i);
    }
    appendContactRows(v, unreadPeers, contacts_, chats_, sortByName, true);
    // New groups, including implicit parents such as Telegram, start closed.
    // Presence/roster refreshes preserve what the user opened in this session.
    for (Groups::const_iterator g = groups.begin(); g != groups.end(); ++g)
        if (!g->first.empty() && collapsed_.find(g->first) == collapsed_.end())
            collapsed_[g->first] = true;
    for (Groups::iterator g = groups.begin(); g != groups.end(); ++g) {
        std::string parent = g->first;
        bool hidden = false;
        while (parent.find('/') != std::string::npos) {
            parent = parent.substr(0, parent.find_last_of('/'));
            if (collapsed_[parent])
                hidden = true;
        }
        if (hidden)
            continue;
        if (hideEmpty && !occupied.count(g->first))
            continue;
        if (!g->first.empty()) {
            std::string shortName = g->first.substr(g->first.find_last_of('/') == std::string::npos
                                                        ? 0
                                                        : g->first.find_last_of('/') + 1);
            QString label = u(shortName);
            if (on[g->first] && !hideOffline)
                label += " (" + QString::number(on[g->first]) + "/" +
                         QString::number(total[g->first]) + ")";
            v.rows.push_back(Row(label, "group-toggle:" + g->first, 0, unreadCount[g->first]));
            if (collapsed_[g->first])
                continue;
        }
        appendContactRows(v, g->second.unread, contacts_, chats_, sortByName);
        appendContactRows(v, g->second.read, contacts_, chats_, sortByName);
    }
    // Keep focus on the same copy when both the pinned and group rows exist.
    for (size_t i = 0; i < v.rows.size(); ++i)
        if (v.rows[i].uin == old.uin && v.rows[i].action == old.action) {
            v.selected = i;
            if (v.rows[i].pinnedUnread == old.pinnedUnread)
                break;
        }
    v.selected = std::max(0, std::min(v.selected, (int)v.rows.size() - 1));
    update();
}
QString Window::messageHeader(const MessageRecord &m) const {
    const QString sender = m.outgoing             ? u("Я")
                           : m.senderName.empty() ? name(m.uin)
                                                  : u(m.senderName);
    const int offset =
        (settingNumber(settings_, "timezone") + settingNumber(settings_, "daylight")) * 60 +
        settingNumber(settings_, "time_offset_minutes");
    return formatChatHeader(sender, m.time, settingFlag(settings_, "show_sender"),
                            settingFlag(settings_, "show_time"),
                            settingFlag(settings_, "display_date"), offset);
}
QString Window::messageText(const MessageRecord &m) const {
    return messageText(m, messageHeader(m));
}
QString Window::messageText(const MessageRecord &m, QString text) const {
    if (!text.isEmpty() && settingFlag(settings_, "show_newlines"))
        text += "\n";
    const std::string display = m.kind == 2 ? videoMessageText(m.text, m.url) : m.text;
    text += u(display);
    if (settingFlag(settings_, "show_smileys")) {
        replaceText(text, "*IN_LOVE*", "<3");
        replaceText(text, "*THUMBS_UP*", "(y)");
        replaceText(text, "*ROFL*", ":D");
    }
    if (m.kind && !(m.kind == 2 && display.find("[видео]") != std::string::npos) &&
        !(m.music && display.find("[аудио") != std::string::npos))
        text += "\n" + attachmentLabel(m);
    return text;
}
void Window::openChat(uint32_t id, bool preload) {
    if (!id)
        return;
    saveDraft();
    while (stack_.size() > 1)
        stack_.pop_back();
    View chat(View::Chat, name(id));
    chat.uin = id;
    push(chat);
    if (std::find(openChatOrder_.begin(), openChatOrder_.end(), id) == openChatOrder_.end())
        openChatOrder_.push_back(id);
    ChatState &state = chats_[id];
    state.stamp = now();
    if (!state.loaded) {
        storage_->loadHistory(id, state.messages, settingNumber(settings_, "chat_messages"));
        state.loaded = true;
    }
    markVisibleChatRead();
    trimChats();
    rebuildChat();
    if (preload)
        requestLastMessage(id);
    restoreCircle(id, false);
}
void Window::requestLastMessage(uint32_t id) {
    if (!id || connectionState_ != Event::Online)
        return;
    std::map<uint32_t, ChatState>::const_iterator chat = chats_.find(id);
    if (chat == chats_.end() || !chat->second.messages.empty())
        return;
    for (std::map<uint32_t, std::string>::const_iterator pending = pending_.begin();
         pending != pending_.end(); ++pending) {
        std::map<uint32_t, uint32_t>::const_iterator target = pendingUin_.find(pending->first);
        if ((pending->second == "last" || pending->second == "restore-chat" ||
             pending->second == "chat-history") &&
            target != pendingUin_.end() && target->second == id)
            return;
    }
    // Java preloads one history record. OpenChat is the separate bridge
    // operation that restores a chat to the roster and may deliver a message.
    Command request(Command::History);
    request.uin = id;
    request.limit = 1;
    request.requestId = client_.nextRequestId();
    pending_[request.requestId] = "last";
    pendingUin_[request.requestId] = id;
    send(request);
}
void Window::rebuildChat() {
    if (view().kind != View::Chat)
        return;
    rebuildChat(view(), true);
}
void Window::rebuildChat(View &v, bool followNew) {
    ChatState &chat = chats_[v.uin];
    int old = v.rows.size();
    v.rows.clear();
    v.title = name(v.uin);
    for (size_t i = 0; i < chat.messages.size(); ++i)
        v.rows.push_back(Row(messageText(chat.messages[i]), "message-menu", v.uin, i));
    if (followNew && v.selected >= old - 1)
        v.selected = std::max(0, (int)v.rows.size() - 1);
    v.selected = std::max(0, std::min(v.selected, int(v.rows.size()) - 1));
    v.top = std::max(0, std::min(v.top, v.selected));
    update();
}
void Window::showHistory(View &v) {
    v.rows.clear();
    for (size_t i = 0; i < v.messages.size(); ++i)
        if (v.directory.empty() || u(v.messages[i].text).lower().find(u(v.directory).lower()) >= 0)
            v.rows.push_back(Row(messageText(v.messages[i]), "message-menu", v.uin, i));
    v.title = name(v.uin) + " (" + QString::number(v.messages.size()) + ")";
}
void Window::resetServerHistory() {
    for (std::map<uint32_t, ChatState>::iterator i = chats_.begin(); i != chats_.end(); ++i) {
        i->second.historyRequest = i->second.historyOffset = i->second.historyBoundary = 0;
        i->second.historyStarted = i->second.historyMore = i->second.historyQueued = false;
    }
}
void Window::history(bool server, bool more) {
    uint32_t id = view().uin;
    if (!id)
        return;
    if (!server) {
        View v(View::History, name(id));
        v.uin = id;
        v.context = "local";
        storage_->loadHistory(id, v.messages, settingNumber(settings_, "history_count"));
        showHistory(v);
        push(v);
        return;
    }
    if (connectionState_ != Event::Online) {
        info(u("Нет соединения"));
        return;
    }
    while (view().kind == View::Popup)
        back();
    if (more && view().kind == View::History && view().context == "server") {
        // Discussion results own their thread cursor in the existing viewer.
        // They must not restart ordinary chat history at offset zero.
        if (view().request)
            return;
        Command request(Command::History);
        request.uin = id;
        request.offset = view().offset;
        request.limit =
            std::max(1, std::min(100, settingNumber(settings_, "server_history_count")));
        request.requestId = client_.nextRequestId();
        if (send(request)) {
            view().request = request.requestId;
            pending_[request.requestId] = "history";
            pendingUin_[request.requestId] = id;
        }
        return;
    }
    if (view().kind != View::Chat || view().uin != id)
        openChat(id, false);
    requestChatHistory(id);
    (void)more; // Both menu commands continue the same chat-owned cursor.
}
void Window::requestChatHistory(uint32_t id) {
    ChatState &chat = chats_[id];
    if (chat.historyRequest)
        return;
    if (chat.historyStarted && !chat.historyMore) {
        info(u(chat.messages.size() >= 200 ? "В чате уже 200 сообщений истории"
                                           : "История полностью загружена"));
        return;
    }
    for (std::map<uint32_t, std::string>::const_iterator i = pending_.begin(); i != pending_.end();
         ++i)
        if (i->second == "last" && pendingUin_[i->first] == id) {
            chat.historyQueued = true;
            info(u("История загрузится после последнего сообщения"));
            return;
        }
    Command c(Command::History);
    c.uin = id;
    c.offset = chat.historyOffset;
    c.limit = std::max(1, std::min(100, settingNumber(settings_, "server_history_count")));
    c.requestId = client_.nextRequestId();
    if (send(c)) {
        chat.historyRequest = c.requestId;
        if (!chat.historyStarted)
            chat.historyBoundary = chat.messages.size();
        pending_[c.requestId] = "chat-history";
        pendingUin_[c.requestId] = id;
        info(u("Загружаю историю…"));
    }
}
const MessageRecord *Window::selectedMessage() const {
    if (!stack_.empty() && view().context == "photo-album" && !view().messages.empty())
        return &view().messages[0];
    const View *v = 0;
    for (size_t n = stack_.size(); n > 0; --n)
        if (stack_[n - 1].kind == View::Chat || stack_[n - 1].kind == View::History) {
            v = &stack_[n - 1];
            break;
        }
    if (!v || v->selected < 0)
        return 0;
    if (v->kind == View::History) {
        return (size_t)v->selected < v->rows.size() &&
                       v->rows[v->selected].action == "message-menu" &&
                       v->rows[v->selected].value < v->messages.size()
                   ? &v->messages[v->rows[v->selected].value]
                   : 0;
    }
    std::map<uint32_t, ChatState>::const_iterator c = chats_.find(v->uin);
    return c != chats_.end() && (size_t)v->selected < c->second.messages.size()
               ? &c->second.messages[v->selected]
               : 0;
}
void Window::search(bool all, bool more) {
    if (more && view().request)
        return;
    if (!more) {
        if (!all) {
            edit(u("Поиск контактов"), "search", "");
            return;
        }
        View v(View::Menu, u("Все чаты"));
        v.context = "all-chats";
        refreshAllChats(v);
        push(v);
    }
    Command c(all ? Command::AllChats : Command::Search);
    c.offset = view().offset;
    c.limit = 20;
    c.text = view().directory;
    c.requestId = client_.nextRequestId();
    if (send(c)) {
        view().request = c.requestId;
        pending_[c.requestId] = all ? "all-chats" : "search";
    }
    update();
}
struct ChatHasUnread {
    const std::map<uint32_t, ChatState> &chats;
    explicit ChatHasUnread(const std::map<uint32_t, ChatState> &states) : chats(states) {}
    bool operator()(const Row &row) const {
        std::map<uint32_t, ChatState>::const_iterator it = chats.find(row.uin);
        return it != chats.end() && it->second.unread;
    }
};
void Window::refreshAllChats(View &v, const Event *page) {
    const Row selected = v.selected >= 0 && v.selected < int(v.rows.size())
                             ? v.rows[v.selected] : Row();
    const int selectedLine = v.selected - v.top;
    if (!v.rows.empty() && v.rows.back().action == "chats-more")
        v.rows.pop_back();
    std::map<uint32_t, size_t> index;
    for (size_t i = 0; i < v.rows.size(); ++i)
        index[v.rows[i].uin] = i;
    uint32_t firstNew = 0;
    if (page) {
        for (size_t i = 0; i < page->contacts.size(); ++i) {
            const ContactRecord &c = page->contacts[i];
            if (!c.uin)
                continue;
            const Row row(u(c.name) + " (" + QString::number(c.uin) + ")", "open", c.uin);
            std::map<uint32_t, size_t>::iterator found = index.find(c.uin);
            if (found == index.end()) {
                index[c.uin] = v.rows.size();
                v.rows.push_back(row);
                if (!firstNew)
                    firstNew = c.uin;
            } else
                v.rows[found->second] = row;
            if (!contact(c.uin))
                contacts_.push_back(c);
        }
        // The server counts its own alphabetical catalogue; pinned rows are local.
        v.offset = page->offset;
        v.more = page->more;
    }
    for (std::map<uint32_t, ChatState>::const_iterator it = chats_.begin(); it != chats_.end();
         ++it) {
        if (!it->second.unread || index.count(it->first))
            continue;
        v.rows.push_back(Row(name(it->first) + " (" + QString::number(it->first) + ")", "open",
                             it->first));
    }
    std::vector<Row>::iterator read =
        std::stable_partition(v.rows.begin(), v.rows.end(), ChatHasUnread(chats_));
    int excess = int(v.rows.end() - read) - 200;
    if (excess > 0) {
        std::vector<Row>::iterator keep = read;
        for (std::vector<Row>::iterator it = read; it != v.rows.end(); ++it) {
            if (excess && it->uin != selected.uin && it->uin != firstNew) {
                --excess;
                continue;
            }
            if (keep != it)
                *keep = *it;
            ++keep;
        }
        v.rows.erase(keep, v.rows.end());
    }
    if (v.more)
        v.rows.push_back(Row(u("Ещё чаты"), "chats-more"));
    uint32_t focus = selected.uin;
    if (selected.action == "chats-more") {
        focus = firstNew;
        v.selected = std::max(0, int(v.rows.size()) - 1);
    }
    for (size_t i = 0; focus && i < v.rows.size(); ++i)
        if (v.rows[i].uin == focus) {
            v.selected = i;
            break;
        }
    v.top = std::max(0, v.selected - selectedLine);
}
void Window::showResults(const Event &e) {
    for (size_t i = 0; i < stack_.size(); ++i) {
        View &v = stack_[i];
        if (v.request != e.requestId)
            continue;
        v.request = 0;
        if (v.context == "all-chats") {
            refreshAllChats(v, &e);
            continue;
        }
        if (!v.rows.empty() && v.rows.back().action == "chats-more")
            v.rows.pop_back();
        for (size_t j = 0; j < e.contacts.size(); ++j) {
            const ContactRecord &c = e.contacts[j];
            v.rows.push_back(Row(u(c.name) + " (" + QString::number(c.uin) + ")", "open", c.uin));
            if (!contact(c.uin))
                contacts_.push_back(c);
        }
        while (v.rows.size() > 200) {
            v.rows.erase(v.rows.begin());
            if (v.selected > 0)
                --v.selected;
        }
        v.more = e.more;
        v.offset = e.offset;
        if (e.more)
            v.rows.push_back(Row(u("Ещё чаты"), "chats-more"));
    }
    update();
}
static const unsigned phonePageSize = 20;

void Window::phonebookPage(uint32_t offset) {
    const bool opening = view().context != "phonebook";
    if (opening) {
        if (connectionState_ != Event::Online) {
            info(u("Подключитесь к мосту"));
            return;
        }
        View book(View::Menu, u("Телефонная книга"));
        book.context = "phonebook";
        push(book);
    }
    if (view().request)
        return;
    Command c(Command::Phonebook);
    c.requestId = client_.nextRequestId();
    c.limit = phonePageSize;
    c.flag = opening;
    c.offset = offset;
    if (send(c)) {
        view().request = c.requestId;
        view().offset = offset;
        if (view().rows.empty())
            view().rows.push_back(Row(u("Загрузка…")));
        pending_[c.requestId] = "phonebook";
    }
    update();
}

void Window::showPhonebook(const Event &e) {
    for (size_t i = 0; i < stack_.size(); ++i) {
        View &v = stack_[i];
        if (v.context != "phonebook" || v.request != e.requestId)
            continue;
        v.rows.clear();
        v.request = 0;
        v.top = v.selected = 0;
        if (e.flag)
            v.rows.push_back(Row(u("Часть контактов недоступна")));
        if (e.offset)
            v.rows.push_back(Row(u("Предыдущая страница"), "phone-page", 0,
                                 e.offset > phonePageSize ? e.offset - phonePageSize : 0));
        v.selected = v.rows.size();
        for (size_t j = 0; j < e.phones.size(); ++j)
            v.rows.push_back(Row(u(e.phones[j].name), "phone:" + e.phones[j].number));
        if (e.phones.empty())
            v.rows.push_back(Row(u("Нет контактов с номером")));
        if (e.more)
            v.rows.push_back(
                Row(u("Следующая страница"), "phone-page", 0, e.offset + e.phones.size()));
        update();
        return;
    }
}

void Window::phoneActions(const QString &name, const std::string &number) {
    View menu(View::Popup, u("Телефон"));
    menu.context = "phone-actions";
    menu.details = name;
    menu.directory = number;
    menu.rows.push_back(Row(u(number)));
    menu.rows.push_back(Row(u("Позвонить"), "phone-call"));
    menu.rows.push_back(Row(u("Скопировать номер"), "phone-copy"));
    menu.rows.push_back(Row(u("Добавить в контакты телефона"), "phone-save"));
    menu.selected = 1;
    push(menu);
}

void Window::showInfo(const Event &e) {
    View info(View::Text, QString::number(e.uin));
    info.context = "contact-info";
    info.uin = e.uin;
    std::map<std::string, std::string>::const_iterator person = e.fields.find("name");
    info.details =
        person != e.fields.end() && !person->second.empty() ? u(person->second) : name(e.uin);
    info.rows.push_back(Row(name(e.uin), "info-field"));
    info.rows.push_back(Row("UIN: " + QString::number(e.uin), "info-field"));
    ContactRecord *entry = contact(e.uin);
    if (entry) {
        info.rows.push_back(Row(status(entry->status), "info-field"));
        if (!entry->group.empty())
            info.rows.push_back(Row(u(entry->group), "info-field"));
    }
    const char *keys[] = {"name",   "kind",  "last",    "username", "members",
                          "region", "phone", "fax",     "address",  "mobile",
                          "age",    "url",   "network", "marks",    "about"};
    const char *labels[] = {"Имя",        "Тип",        "Фамилия", "Логин",
                            "Участников", "Область",    "Телефон", "Факс",
                            "Адрес",      "Мобильный",  "Возраст", "Домашняя страница",
                            "Сеть",       "Примечания", "О себе"};
    for (unsigned i = 0; i < sizeof(keys) / sizeof(keys[0]); ++i) {
        std::map<std::string, std::string>::const_iterator field = e.fields.find(keys[i]);
        if (field == e.fields.end() || field->second.empty() ||
            (field->first == "age" && field->second == "0"))
            continue;
        std::string number;
        if (field->first == "phone" || field->first == "mobile")
            number = phoneNumber(field->second);
        info.rows.push_back(Row(u(labels[i]) + ": " + u(field->second),
                                number.empty() ? "info-field" : "phone:" + number));
    }
    if (!e.text.empty() && e.text != std::string(name(e.uin).utf8()) &&
        (e.fields.find("name") == e.fields.end() || e.fields.find("name")->second != e.text))
        info.rows.push_back(Row(u(e.text), "info-field"));
    if (infoAvatarUin_ == e.uin && !infoAvatar_.isNull())
        info.rows.insert(info.rows.begin(), Row(QString::null, "info-avatar-view", e.uin));
    bool replaced = false;
    for (size_t i = 0; i < stack_.size(); ++i)
        if (stack_[i].context == "contact-info" && stack_[i].request == e.requestId) {
            stack_[i] = info;
            replaced = true;
            break;
        }
    if (!replaced)
        push(info);
    else
        update();
    if (entry && !entry->avatarHash.empty() && connectionState_ == Event::Online &&
        infoAvatarUin_ != e.uin) {
        infoAvatar_ = QPixmap();
        infoAvatarUin_ = 0;
        Command avatar(Command::Avatar);
        avatar.uin = e.uin;
        avatar.token = entry->avatarHash;
        avatar.requestId = client_.nextRequestId();
        if (send(avatar)) {
            pending_[avatar.requestId] = "info-avatar";
            pendingUin_[avatar.requestId] = e.uin;
        }
    }
}
void Window::trimChats() {
    size_t loaded = 0;
    for (std::map<uint32_t, ChatState>::iterator i = chats_.begin(); i != chats_.end(); ++i)
        if (i->second.loaded)
            ++loaded;
    while (loaded > 8) {
        std::map<uint32_t, ChatState>::iterator oldest = chats_.end();
        for (std::map<uint32_t, ChatState>::iterator i = chats_.begin(); i != chats_.end(); ++i) {
            if (!i->second.loaded || i->second.unread ||
                (!editAction_.empty() && i->first == editUin_))
                continue;
            bool visible = false;
            for (size_t j = 0; j < stack_.size(); ++j)
                if (stack_[j].kind == View::Chat && stack_[j].uin == i->first) {
                    visible = true;
                    break;
                }
            if (visible)
                continue;
            if (oldest == chats_.end() || i->second.stamp < oldest->second.stamp)
                oldest = i;
        }
        if (oldest == chats_.end())
            break;
        openChatOrder_.erase(
            std::remove(openChatOrder_.begin(), openChatOrder_.end(), oldest->first),
            openChatOrder_.end());
        // Retire only this chat's preload/page. A late result (including an
        // error) belongs to the evicted page, even if the chat has reopened.
        for (std::map<uint32_t, uint32_t>::iterator target = pendingUin_.begin();
             target != pendingUin_.end();) {
            if (target->second == oldest->first) {
                std::map<uint32_t, std::string>::iterator request = pending_.find(target->first);
                if (request != pending_.end() &&
                    (request->second == "chat-history" || request->second == "last")) {
                    Command cancel(Command::CancelRequest);
                    cancel.requestId = target->first;
                    client_.submit(cancel);
                    pending_.erase(request);
                    pendingUin_.erase(target++);
                    continue;
                }
            }
            ++target;
        }
        std::vector<MessageRecord>().swap(oldest->second.messages);
        oldest->second = ChatState(); // Keep the roster's chat marker, discard its page cursor.
        --loaded;
    }
}
void Window::quietToggle(uint32_t id, bool enabled) {
    std::vector<uint32_t> values = quiet_;
    std::vector<uint32_t>::iterator found = std::find(values.begin(), values.end(), id);
    if (enabled && found == values.end()) {
        if (values.size() >= 256) {
            info(u("В тихом списке уже 256 чатов"));
            return;
        }
        values.push_back(id);
    }
    if (!enabled && found != values.end())
        values.erase(found);
    std::string error;
    if (!storage_->saveQuietChats(values, error)) {
        info(u(error));
        return;
    }
    quiet_ = values;
    Command c(Command::QuietChats);
    c.uins = quiet_;
    if (connectionState_ == Event::Online && !send(c))
        info(u("Сохранено. Применится при подключении"));
    else
        info(u("Сохранено"));
}
} // namespace tmm
