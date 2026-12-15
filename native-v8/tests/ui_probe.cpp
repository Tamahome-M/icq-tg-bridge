#include "application.h"
#include "window.h"
#include "storage.h"
#include "ui_settings.h"
#include "ui_language.h"
#include "input_indicator.h"
#include "system_menu.h"
#include "status_icon.h"
#include <ZListBox.h>
#include <ZMultiLineEdit.h>
#include <ZKbInputField.h>
#include <ZKeyDef.h>
#include <qapplication.h>
#include <qimage.h>
#include <qpainter.h>
#include <qfontmetrics.h>
#include <qtimer.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <errno.h>
#include <sys/socket.h>
#include <string.h>
#include <unistd.h>
extern "C" void UTIL_SetPowerOnHandleStatus(int);
extern "C" void UTIL_SetFlipStatus(int);
extern "C" void UTIL_SetKeypadLockStatus(bool);
void checkPaint(QWidget &, const char *);
int paintedSprites(QWidget &, const QPixmap &, int sprite, int minY, int maxY);
struct NotificationCall {
    QString file;
    int volume, vibration;
    NotificationCall(const QString &f, int v, int b) : file(f), volume(v), vibration(b) {}
};
static std::vector<NotificationCall> notifications;
static QString coverTitle, coverBody;
static int coverCalls;
extern "C" void __wrap__ZN3tmm8Platform12externalTextERK7QStringS3_i(
    tmm::Platform *, const QString &title, const QString &text, int) {
    coverTitle = title;
    coverBody = text;
    ++coverCalls;
}
extern "C" void __wrap__ZN3tmm8Platform13notifyMessageERK7QStringii(tmm::Platform *,
                                                                    const QString &file, int volume,
                                                                    int vibration) {
    notifications.push_back(NotificationCall(file, volume, vibration));
}
void checkInputIndicator(tmm::InputIndicator &);
void scheduleNetworkWorker(int);
void runNetworkWorker();
void checkForeground(tmm::Platform &, QWidget &);
void checkVideoParent(QWidget &);
namespace tmm {
class UiProbe {
    static unsigned checks;
    static void require(bool value, const char *name) {
        if (!value) {
            fprintf(stderr, "UI FAIL: %s\n", name);
            exit(2);
        }
        ++checks;
        fprintf(stderr, "UI PASS: %s\n", name);
        fflush(stderr);
    }
    static MessageRecord message(uint32_t uin, unsigned serial, bool silent) {
        MessageRecord m;
        m.uin = uin;
        m.cookie = serial;
        m.text = "Hello from Telegram";
        m.senderName = "Alice";
        m.time = time(0);
        m.silent = silent;
        m.nativeId = std::string(8, (char)serial);
        return m;
    }
    static void menuIcon(Window &w, int row, const QPixmap &atlas, unsigned sprite) {
        ZListBox *list = w.systemMenu_->list();
        require(w.systemMenuVisible() && list->isVisible() && row < list->count(),
                "icon row uses the visible native system list");
        ZListBoxItem *item = static_cast<ZListBoxItem *>(list->item(row));
        QList<QPixmap> icons = item->getSubItemIcon(0, 0);
        QPixmap expected;
        expected.convertFromImage(atlas.convertToImage().copy(sprite * 16, 0, 16, 16));
        require(icons.count() == 1 && icons.first() &&
                    icons.first()->convertToImage() == expected.convertToImage(),
                "native item retains the exact Java sprite");
    }
    static void statusMenu(Window &w) {
        const unsigned saved = w.settings_.getInt("status", 0);
        w.settings_.setInt("status", 0x2001);
        w.home();
        w.mainMenu();
        unsigned statusRow = 0;
        while (statusRow < w.view().rows.size() && w.view().rows[statusRow].action != "status")
            ++statusRow;
        require(statusRow < w.view().rows.size(), "main menu exposes Status");
        menuIcon(w, statusRow, w.statusIcons_, 12);
        w.activate(w.view().rows[statusRow]);
        require(w.view().context == "status-menu" && w.view().rows.size() == 13 &&
                    w.view().selected == 12,
                "Java status chooser selects the current status");
        for (unsigned i = 0; i < w.view().rows.size(); ++i)
            menuIcon(w, i, w.statusIcons_, statusIcon(w.view().rows[i].value));
        w.activate(w.view().rows[4]);
        require(w.view().context == "main-menu", "choosing status returns to main menu");
        menuIcon(w, statusRow, w.statusIcons_, 5);
        w.settings_.setInt("status", saved);
        w.home();
    }
    static unsigned groupIndex(Window &w, const std::string &name) {
        for (unsigned i = 0; i < w.view().rows.size(); ++i)
            if (w.view().rows[i].action == "group-toggle:" + name)
                return i;
        require(false, "expected roster group exists");
        return 0;
    }
    static void rosterSprite(Window &w, const QPixmap &atlas, unsigned sprite) {
        require(!w.systemMenuVisible() && paintedSprites(w, atlas, sprite, 29, 294) > 0,
                "contact list paints the Java atlas cell in its body");
    }
    static void contactSprite(Window &w, uint32_t peer, const QPixmap &atlas, int sprite,
                              unsigned occurrence = 0) {
        const int line = std::max(17, w.fontMetrics().height());
        for (unsigned i = 0; i < w.view().rows.size(); ++i) {
            if (w.view().rows[i].uin != peer)
                continue;
            if (occurrence) {
                --occurrence;
                continue;
            }
            const int y = 29 + (int(i) - w.view().top) * line + (line - 16) / 2;
            require(paintedSprites(w, atlas, sprite, y, y + 1) == 1,
                    "correct peer row paints the expected Java sprite");
            return;
        }
        require(false, "expected peer is visible in roster");
    }
    static void typingIndicator(Window &w, uint32_t alice, uint32_t bob) {
        const std::string mode = settingValue(w.settings_, "typing_sound");
        const unsigned long previousStart = w.startedAt_;
        const size_t sounds = notifications.size();
        w.startedAt_ = 0;
        w.settings_.set("typing_sound", "display");
        Event typing(Event::Typing);
        typing.uin = alice;
        typing.flag = true;
        require(w.chats_.find(alice) == w.chats_.end(), "typing fixture starts with unopened contact");
        w.consume(typing);
        contactSprite(w, alice, w.messageIcons_, 4);
        require(w.chats_.find(alice) == w.chats_.end() && notifications.size() == sounds,
                "display-only typing on roster does not open a chat or play a sound");
        w.openChat(bob, false);
        w.notice_ = w.ticker_ = QString::null;
        require(!paintedSprites(w, w.messageIcons_, 4, 0, 29),
                "typing from Alice does not change Bob's title");
        w.openChat(alice, false);
        require(paintedSprites(w, w.messageIcons_, 4, 0, 29) == 1,
                "active contact's title draws the Java typing sprite");
        typing.flag = false;
        w.consume(typing);
        require(!paintedSprites(w, w.messageIcons_, 4, 0, 29),
                "typing stop clears the painted title immediately");
        w.settings_.set("typing_sound", "tone");
        typing.flag = true;
        w.consume(typing);
        w.consume(typing);
        require(notifications.size() == sounds + 1, "repeated start plays the typing sound once");
        MessageRecord arrival = message(alice, 482, true);
        w.incoming(arrival);
        require(!paintedSprites(w, w.messageIcons_, 4, 0, 29),
                "receiving the message ends the typing indication");
        w.home();
        w.consume(typing);
        Event offline(Event::Presence);
        offline.uin = alice;
        offline.status = 0xffffffffU;
        w.consume(offline);
        require(!paintedSprites(w, w.messageIcons_, 4, 29, 294),
                "offline contact loses typing on roster");
        w.settings_.set("typing_sound", "");
        w.consume(typing);
        require(!paintedSprites(w, w.messageIcons_, 4, 29, 294),
                "disabled typing mode suppresses the roster icon");
        w.settings_.set("typing_sound", mode);
        w.startedAt_ = previousStart;
    }
    static void manualDisconnect(Window &w) {
        const std::string grouped = settingValue(w.settings_, "use_groups");
        const std::string hidden = settingValue(w.settings_, "hide_offline");
        w.contacts_.clear();
        w.chats_.clear();
        w.settings_.setInt("use_groups", 1);
        w.settings_.setInt("hide_offline", 0);
        ContactRecord first;
        first.uin = 1009001;
        first.name = "First";
        first.group = "Telegram";
        first.status = 0;
        first.inRoster = true;
        ContactRecord second = first;
        second.uin++;
        second.name = "Second";
        second.status = 32;
        w.contacts_.push_back(first);
        w.contacts_.push_back(second);
        w.chats_[first.uin].unread = 2;
        w.connectionState_ = Event::Online;
        w.generation_ = 123;
        w.collapsed_["Telegram"] = false;
        w.home();
        require(w.view().rows.size() == 4 &&
                    w.view().rows[groupIndex(w, "Telegram")].text.find("(2/2)") >= 0,
                "disconnect fixture starts with online contacts and a live group counter");
        w.mainMenu();
        require(w.activateJavaMenu(Row(QString::null, "disconnect")),
                "manual disconnect follows the real main menu action");
        require(w.manualDisconnect_ && w.connectionState_ == Event::Disconnected &&
                    !w.generation_ && w.contact(first.uin)->status == 0xffffffffU &&
                    w.contact(second.uin)->status == 0xffffffffU,
                "manual disconnect clears presence before retired worker events can arrive");
        require(w.chats_[first.uin].unread == 2, "disconnect preserves unread messages");
        w.back();
        require(w.view().kind == View::Roster && w.view().rows[groupIndex(w, "Telegram")].text.find("(2/2)") < 0,
                "Back rebuilds roster counters changed while the main menu was open");
        rosterSprite(w, w.statusIcons_, 6);
        w.settings_.setInt("hide_offline", 1);
        w.rebuildRoster();
        bool firstVisible = false, secondVisible = false;
        for (unsigned i = 0; i < w.view().rows.size(); ++i) {
            firstVisible = firstVisible || w.view().rows[i].uin == first.uin;
            secondVisible = secondVisible || w.view().rows[i].uin == second.uin;
        }
        require(firstVisible && !secondVisible,
                "offline filtering removes read contacts but keeps unread chats after disconnect");
        w.settings_.set("use_groups", grouped);
        w.settings_.set("hide_offline", hidden);
        w.contacts_.clear();
        w.chats_.clear();
        w.home();
    }
    static void connectionSplash(Window &w) {
        const QFont originalFont = w.font();
        const unsigned state = w.connectionState_, progress = w.connectionProgress_;
        const QString stage = w.connectionStage_;
        const char *stages[] = {"Открытие доступа в сеть",
                                "Определение адреса сервера",
                                "Соединение с сервером",
                                "Соединение и защита TMME",
                                "Подключение к сеансу",
                                "Согласование протокола",
                                "Получение контактов",
                                "Подготовка контакт-листа",
                                "Повторное подключение…",
                                "Ожидание перед повторным подключением",
                                "Очень длинная дополнительная строка\nс переносом для проверки"};
        w.home();
        require(!w.locked_, "connection renderer fixture is unlocked");
        w.connectionState_ = Event::Connecting;
        w.connectionProgress_ = 65;
        for (unsigned language = 0; language < 2; ++language) {
            setUiLanguage(language ? "en" : "ru");
            for (unsigned size = 0; size < 2; ++size) {
                QFont font = originalFont;
                font.setPointSize(size ? 24 : 16);
                w.setFont(font);
                for (unsigned i = 0; i < sizeof(stages) / sizeof(stages[0]); ++i) {
                    w.connectionStage_ = QString::fromUtf8(stages[i]);
                    // Render into the actual frame even if a previous lifecycle
                    // check left the QWidget hidden. repaint() then does nothing.
                    if (w.frame_.size() != w.size())
                        w.frame_.resize(w.size());
                    QPainter painter(&w.frame_);
                    w.drawSplash(painter);
                    painter.end();
                    const QImage frame = w.frame_.convertToImage();
                    const int top =
                        w.height() - std::max(20, QFontMetrics(w.font()).height() + 2) - 6;
                    // Compare colors after conversion to the firmware pixmap
                    // format; it quantizes palette RGB to six bits per channel.
                    const unsigned background = frame.pixel(0, 0) & 0xffffff;
                    if (!language && !size && !i)
                        fprintf(stderr, "SPLASH palette=%08x background=%08x above=%08x bar=%08x\n",
                                w.bodyColor(1).rgb(), background, frame.pixel(0, top - 1),
                                frame.pixel(0, top));
                    require((frame.pixel(0, top - 1) & 0xffffff) == background,
                            "connection bar stays one line for long RU/EN stages and large fonts");
                    require((frame.pixel(0, top) & 0xffffff) != background,
                            "connection progress remains visible below the single-line boundary");
                }
            }
        }
        QPixmap expected("logo.png");
        require(!expected.isNull() && expected.width() == 96 && expected.height() == 96 &&
                    w.splashLogo_.convertToImage() == expected.convertToImage(),
                "fullscreen splash uses the packaged TeleMotoMax icon");
        setUiLanguage(settingValue(w.settings_, "language"));
        w.setFont(originalFont);
        w.connectionState_ = state;
        w.connectionProgress_ = progress;
        w.connectionStage_ = stage;
        w.home();
    }
    static void rosterSorting(Window &w, uint32_t alice, uint32_t bob) {
        const std::string sort = settingValue(w.settings_, "sort_by"),
                          grouped = settingValue(w.settings_, "use_groups"),
                          hidden = settingValue(w.settings_, "hide_offline"),
                          hideEmpty = settingValue(w.settings_, "hide_empty");
        const uint32_t aliceStatus = w.contact(alice)->status, bobStatus = w.contact(bob)->status;
        const std::string aliceName = w.contact(alice)->name, bobName = w.contact(bob)->name;
        w.settings_.set("sort_by", "status");
        w.settings_.setInt("use_groups", 1);
        w.settings_.setInt("hide_offline", 0);
        w.contact(alice)->status = 0;
        w.contact(bob)->status = 0xffffffffU;
        w.home();
        require(w.view().rows.size() == 3 && w.view().rows[1].uin == alice &&
                    w.view().rows[2].uin == bob,
                "read chats retain status order within their group");
        w.view().selected = 1;
        const unsigned long alert = w.lastAlert_;
        w.incoming(message(bob, 304, true));
        require(w.view().rows.size() == 4 && w.view().rows[0].uin == bob &&
                    groupIndex(w, "Telegram") == 1 && w.view().rows[2].uin == bob &&
                    w.view().rows[3].uin == alice && w.lastAlert_ == alert,
                "silent offline arrival moves to the top both globally and within Telegram");
        require(w.unread() == 1 && w.view().rows[0].value == 1 &&
                    w.view().rows[1].value == 1 && w.view().rows[2].value == 1,
                "both rows and the group show the same single unread message");
        require(w.view().selected == 3, "arrival preserves the selected read contact");
        w.settings_.set("sort_by", "name");
        w.settings_.setInt("hide_offline", 1);
        w.rebuildRoster();
        require(w.view().rows.size() == 4 && w.view().rows[0].uin == bob &&
                    w.view().rows[2].uin == bob && w.view().rows[3].uin == alice,
                "both unread rows precede read peers with alphabetical sort and offline filtering");
        w.settings_.setInt("use_groups", 0);
        w.rebuildRoster();
        require(w.view().rows.size() == 2 && w.view().rows[0].uin == bob &&
                    w.view().rows[1].uin == alice,
                "flat list shows the unread peer once at the top");
        w.settings_.setInt("use_groups", 1);
        w.settings_.set("sort_by", "status");
        w.rebuildRoster();
        w.view().selected = 2;
        w.incoming(message(alice, 305, true));
        require(w.view().rows.size() == 5 && w.view().rows[0].uin == alice &&
                    w.view().rows[1].uin == bob && groupIndex(w, "Telegram") == 2 &&
                    w.view().rows[3].uin == alice && w.view().rows[4].uin == bob &&
                    w.view().rows[2].value == 2 && w.unread() == 2,
                "unread peers retain status order in both blocks and count once each");
        require(w.view().selected == 4, "arrival keeps focus on the group copy of Bob");
        w.view().selected = 1;
        w.rebuildRoster();
        require(w.view().selected == 1, "refresh keeps focus on the global copy of Bob");
        w.view().selected = 3;
        w.activate(w.view().rows[3]);
        require(w.view().kind == View::Chat && w.view().uin == alice,
                "the group copy opens Alice's conversation");
        w.home();
        require(w.view().rows.size() == 4 && w.view().rows[0].uin == bob &&
                    w.view().rows[2].uin == bob && w.view().rows[3].uin == alice &&
                    w.unread() == 1,
                "reading clears Alice's global row and restores her normal group position");
        w.view().selected = 0;
        w.activate(w.view().rows[0]);
        require(w.view().kind == View::Chat && w.view().uin == bob,
                "the global copy opens Bob's conversation");
        w.home();
        require(w.view().rows.size() == 2 && w.view().rows[1].uin == alice && w.unread() == 0,
                "read offline chat disappears from both positions under the offline filter");
        w.settings_.setInt("hide_offline", 0);
        w.rebuildRoster();
        require(w.view().rows.size() == 3 && w.view().rows[1].uin == alice &&
                    w.view().rows[2].uin == bob,
                "reading restores the ordinary contact order");
        const std::string originalGroup = w.contact(bob)->group;
        w.contact(bob)->group = "Z/Nested";
        w.collapsed_["Z"] = true;
        w.collapsed_["Z/Nested"] = true;
        w.settings_.setInt("hide_offline", 1);
        w.settings_.setInt("hide_empty", 1);
        w.rebuildRoster();
        w.view().selected = groupIndex(w, "Telegram");
        w.incoming(message(bob, 484, true));
        require(w.view().rows.size() == 4 && w.view().rows[0].uin == bob &&
                    groupIndex(w, "Telegram") == 1 && w.view().rows[2].uin == alice &&
                    groupIndex(w, "Z") == 3 && w.view().rows[3].value == 1 &&
                    w.collapsed_["Z"] && w.view().selected == 1,
                "nested arrival pins the peer globally and marks its folded parent without stealing focus");
        rosterSprite(w, w.messageIcons_, 0);
        w.incoming(message(alice, 485, true));
        require(w.view().rows.size() == 5 && w.view().rows[0].uin == alice &&
                    w.view().rows[1].uin == bob && groupIndex(w, "Telegram") == 2 &&
                    w.view().rows[3].uin == alice && groupIndex(w, "Z") == 4,
                "expanded group shows its unread member while folded group keeps its children hidden");
        w.activate(w.view().rows[groupIndex(w, "Z")]);
        require(w.view().rows.size() == 6 && groupIndex(w, "Z/Nested") == 5 &&
                    w.view().rows[5].value == 1 && w.collapsed_["Z/Nested"],
                "opening the parent keeps the nested subgroup folded and its count intact");
        ContactRecord sibling = *w.contact(alice);
        sibling.uin = 899043;
        sibling.group = "Z/Nested";
        w.contacts_.push_back(sibling);
        w.activate(w.view().rows[groupIndex(w, "Z/Nested")]);
        require(w.view().rows.size() == 8 && w.view().rows[1].uin == bob &&
                    w.view().rows[6].uin == bob && w.view().rows[7].uin == sibling.uin,
                "nested unread peer stays pinned globally and precedes its read sibling in its own subgroup");
        w.openChat(bob, false);
        w.home();
        require(w.view().rows.size() == 6 && w.view().rows[0].uin == alice &&
                    w.view().rows[2].uin == alice && w.view().rows[5].uin == sibling.uin &&
                    w.view().rows[groupIndex(w, "Z")].value == 0 && w.unread() == 1,
                "reading nested offline chat clears both copies and only its group's unread count");
        w.contacts_.pop_back();
        w.openChat(alice, false);
        w.home();
        w.contact(bob)->group.clear();
        w.settings_.setInt("hide_offline", 0);
        w.rebuildRoster();
        w.incoming(message(bob, 486, true));
        require(w.view().rows.size() == 3 && w.view().rows[0].uin == bob &&
                    groupIndex(w, "Telegram") == 1 && w.view().rows[2].uin == alice,
                "peer without a group has just one unread row even in grouped mode");
        w.openChat(bob, false);
        w.home();
        w.settings_.set("hide_empty", hideEmpty);
        w.contact(bob)->group = originalGroup;
        w.contact(alice)->name = "A away";
        w.contact(alice)->status = 1;
        w.contact(bob)->name = "Z online";
        w.contact(bob)->status = 0;
        w.rebuildRoster();
        require(w.view().rows[1].uin == bob && w.view().rows[2].uin == alice,
                "Java status sorting distinguishes online from away before sorting names");
        w.settings_.set("sort_by", "name");
        w.contact(alice)->name = "alpha";
        w.contact(bob)->name = "Beta";
        w.rebuildRoster();
        require(w.view().rows[1].uin == alice && w.view().rows[2].uin == bob,
                "Latin names sort without case like Java");
        w.contact(alice)->name = "анна";
        w.contact(bob)->name = "Борис";
        w.rebuildRoster();
        require(w.view().rows[1].uin == alice && w.view().rows[2].uin == bob,
                "Cyrillic names sort without case like Java");
        w.contact(alice)->name = aliceName;
        w.contact(bob)->name = bobName;
        w.settings_.set("sort_by", sort);
        w.settings_.set("use_groups", grouped);
        w.settings_.set("hide_offline", hidden);
        w.contact(alice)->status = aliceStatus;
        w.contact(bob)->status = bobStatus;
        w.home();
        w.openChat(alice, false);
    }
#include "all_chats_probe.inc"
    static void contactScene(Window &w) {
        w.settings_.set("uin", "123456");
        w.settings_.setInt("use_groups", 1);
        w.settings_.setInt("hide_offline", 0);
        w.settings_.setInt("hide_empty", 0);
        w.settings_.set("typing_sound", "display");
        w.settings_.setInt("ticker", 0);
        w.selectScope();
        w.contacts_.clear();
        w.chats_.clear();
        ContactRecord first;
        first.name = "Анна";
        first.group = "Telegram";
        first.uin = 1000001;
        first.inRoster = true;
        first.status = 0;
        ContactRecord second = first;
        second.name = "Борис";
        second.uin = 1000002;
        w.contacts_.push_back(first);
        w.contacts_.push_back(second);
        w.collapsed_["Telegram"] = false;
        w.home();
        typingIndicator(w, first.uin, second.uin);
        rosterSorting(w, first.uin, second.uin);
        w.home();
        allChatsProbe(w);
        ContactRecord otherGroup = first;
        otherGroup.name = "Мария";
        otherGroup.group = "MAX";
        otherGroup.uin = 1000003;
        w.contacts_.push_back(otherGroup);
        w.collapsed_["MAX"] = false;
        w.incoming(message(second.uin, 640, true));
        Event typing(Event::Typing);
        typing.uin = first.uin;
        typing.flag = true;
        w.consume(typing);
        w.notice_ = w.ticker_ = QString::null;
        contactSprite(w, first.uin, w.messageIcons_, 4);
        contactSprite(w, second.uin, w.messageIcons_, 0);
        contactSprite(w, second.uin, w.messageIcons_, 0, 1);
        require(w.view().rows.size() == 6 && w.view().rows[0].uin == second.uin &&
                    groupIndex(w, "MAX") == 1 && w.view().rows[2].uin == otherGroup.uin &&
                    groupIndex(w, "Telegram") == 3 && w.view().rows[4].uin == second.uin &&
                    w.view().rows[5].uin == first.uin && w.unread() == 1,
                "Boris appears first globally and in Telegram with the same unread message");
        w.view().selected = 4;
        checkPaint(w, "contacts");
    }
    static void notificationPolicy(Window &w, uint32_t id) {
        // Exercise both Qt connections without touching the speaker. The
        // missing-finish timer itself is exercised by media-start-test.
        QObject *sound = w.platform_.child(0, "tmm::MediaController");
        // Do not pump unrelated roster/visibility events mid-scenario.
        struct Pulse : public QTimer {
            void fire() { emit timeout(); }
        } pulse;
        require(sound && QObject::connect(&pulse, SIGNAL(timeout()), sound,
                                         SIGNAL(notificationTimedOut())),
                "found platform notification controller");
        const QString notice = w.notice_;
        const size_t logged = w.log_.size();
        pulse.fire();
        require(w.log_.size() == logged + 1 &&
                    w.log_.back().find("Звук уведомления остановлен") != std::string::npos &&
                    w.notice_ == notice,
                "notification timeout reaches the connection log without a popup");
        MessageRecord m = message(id, 300, false);
        size_t before = notifications.size();
        struct timespec stamp;
        clock_gettime(CLOCK_MONOTONIC, &stamp);
        w.startedAt_ = (unsigned long)stamp.tv_sec * 1000 + stamp.tv_nsec / 1000000;
        w.lastAlert_ = 0;
        w.notify(m);
        require(notifications.size() == before, "startup's first minute suppresses audio API");
        w.startedAt_ = 0;
        w.settings_.set("sound_unlocked", "tg.mp3");
        w.settings_.setInt("volume_unlocked", 30);
        w.settings_.setInt("vibration_unlocked", 100);
        w.notify(m);
        require(notifications.size() == before + 1 &&
                    notifications.back().file == "sounds/tg.mp3" &&
                    notifications.back().volume == 30 && notifications.back().vibration == 100,
                "normal notification reaches audio API with selected file, level and vibration");
        w.notify(m);
        require(notifications.size() == before + 1, "burst gate suppresses repeated audio calls");
        w.settings_.set("sound_locked", "message.mp3");
        w.settings_.setInt("volume_locked", 70);
        w.settings_.setInt("vibration_locked", 500);
        w.locked_ = true;
        w.lastAlert_ = 0;
        w.notify(m);
        require(notifications.size() == before + 2 &&
                    notifications.back().file == "sounds/message.mp3" &&
                    notifications.back().volume == 70 && notifications.back().vibration == 500,
                "PIN lock uses the separate locked notification profile");
        w.locked_ = false;
        w.closed_ = true;
        w.lastAlert_ = 0;
        w.notify(m);
        require(notifications.size() == before + 3 &&
                    notifications.back().file == "sounds/message.mp3" &&
                    notifications.back().volume == 70,
                "closed flip uses the locked notification profile");
        require(coverTitle == "TeleMotoMax" && !coverBody.contains(w.name(id)),
                "explicit legacy count-only setting hides names");
        const unsigned savedCount = w.chats_[id].unread;
        w.settings_.remove("external_preview");
        w.chats_[id].unread = 1;
        const QString chat = w.name(id);
        const QString count = QString::fromUtf8("1 новое сообщение");
        MessageRecord direct = m;
        direct.senderName.clear();
        direct.text = "Private message";
        w.notify(direct);
        require(!chat.isEmpty() && coverBody == chat + "\n" + count,
                "envelope body includes direct contact even without a sender field or visible title");
        direct.senderName = chat.utf8().data();
        w.notify(direct);
        require(coverBody == chat + "\n" + count, "direct contact is shown only once");
        direct.uin = 9876543;
        direct.senderName = "  Мария  ";
        w.chats_[direct.uin].unread = 1;
        w.notify(direct);
        require(coverBody == QString::fromUtf8("Мария\n1 новое сообщение"),
                "a supplied sender replaces the unresolved numeric ID");
        w.chats_.erase(direct.uin);
        const QString names = "Anna\n" + chat + "\n";
        MessageRecord group = m;
        group.senderName = "Anna";
        group.text = "  Hello\n  from   V8  ";
        w.notify(group);
        require(coverTitle == "TeleMotoMax" && coverBody == names + count,
                "default outer card shows chat, count and author without message text");
        w.chats_[id].unread = 22;
        w.notify(group);
        require(coverBody == names + QString::fromUtf8("22 новых сообщения") &&
                    notifications.size() == before + 3,
                "burst refreshes per-chat count without extra sound");
        w.settings_.set("external_preview", "1");
        w.chats_[id].unread = 11;
        w.notify(group);
        require(coverBody == names + QString::fromUtf8("11 новых сообщений\nHello from V8"),
                "text mode normalizes newlines and handles 11");
        setUiLanguage("en");
        w.chats_[id].unread = 21;
        group.text = std::string(80, 'x');
        w.notify(group);
        require(coverBody == names + "21 new messages\n" +
                                 QString::fromLatin1(std::string(61, 'x').c_str()) + "...",
                "long preview fits and English plural differs from Russian");
        setUiLanguage("ru");
        w.chats_[id].unread = 11;
        group.kind = 2;
        group.text = group.url = "https://example.invalid/private";
        w.notify(group);
        require(coverBody.contains(QString::fromUtf8("[видео]")) && !coverBody.contains("private"),
                "attachment preview does not disclose a bridge link");
        w.locked_ = true;
        w.notify(group);
        require(coverTitle == "TeleMotoMax" && !coverBody.contains("Anna") &&
                    !coverBody.contains("[") && coverBody == QString::number(w.unread()) +
                                                           QString::fromUtf8(" новых сообщений"),
                "PIN lock permits only the aggregate unread count");
        const std::string pin = settingValue(w.settings_, "lock_pin");
        w.settings_.set("lock_pin", "");
        w.notify(group);
        require(coverBody == names + QString::fromUtf8("11 новых сообщений"),
                "keypad lock without PIN keeps names but hides attachments");
        group.kind = 0;
        group.text = "Private text";
        w.notify(group);
        require(coverBody == names + QString::fromUtf8("11 новых сообщений"),
                "keypad lock suppresses text even with text previews enabled");
        w.settings_.set("external_preview", "2");
        direct.uin = id;
        direct.senderName.clear();
        w.notify(direct);
        require(coverBody == chat + QString::fromUtf8("\n11 новых сообщений"),
                "default name and count remain after auto-lock without a PIN");
        w.settings_.set("external_preview", "0");
        w.notify(group);
        require(!coverBody.contains(chat) && !coverBody.contains("Anna") &&
                    !coverBody.contains("Private"),
                "count-only stays private on keypad lock without a PIN");
        w.settings_.set("lock_pin", pin);
        w.locked_ = false;
        const int published = coverCalls;
        w.settings_.set("external_preview", "3");
        w.notify(group);
        require(coverCalls == published, "disabled card stays hidden");
        w.settings_.set("external_preview", "0");
        w.chats_[id].unread = savedCount;
        w.closed_ = false;
        w.lastAlert_ = 0;
        m.silent = true;
        w.notify(m);
        m.silent = false;
        w.quiet_.push_back(id);
        w.notify(m);
        w.quiet_.pop_back();
        w.silent_ = true;
        w.notify(m);
        w.silent_ = false;
        require(notifications.size() == before + 3 && w.lastAlert_ == 0,
                "bridge silence, quiet whitelist and global mute never enter audio API");
        w.settings_.set("sound_unlocked", "");
        w.settings_.setInt("vibration_unlocked", 0);
        w.lastAlert_ = 0;
    }
    static void menus(Window &w) {
        w.home();
        w.notice_ = QString::null;
        w.mainMenu();
        ZListBox *list = w.systemMenu_->list();
        require(list->isVisible() && list->count() == int(w.view().rows.size()),
                "command menu uses the actual Motorola list");
        unsigned revision = w.systemMenu_->revision();
        QKeyEvent down(QEvent::KeyPress, KEYCODE_DOWN, 0, 0);
        QApplication::sendEvent(list->viewport(), &down);
        require(w.view().selected == 1 && list->currentItem() == 1 &&
                    w.systemMenu_->revision() == revision,
                "native menu key moves once without rebuilding rows");
        w.update();
        require(w.systemMenu_->revision() == revision, "idle update reuses native menu objects");
        w.back();
        require(!list->isVisible(), "back from menu hides native list");
        View empty(View::Menu, QString::fromLatin1("Search"));
        w.push(empty);
        require(!list->isVisible() && !w.systemMenuVisible(),
                "empty results leave the no-messages hint visible");
        w.view().request = 101;
        w.update();
        require(!list->isVisible() && !w.systemMenuVisible(),
                "pending results leave the loading hint visible");
        w.view().request = 0;
        w.back();
        w.showSettings("account");
        ZSettingItem *setting = static_cast<ZSettingItem *>(list->firstItem());
        require(setting && setting->getSubItemCount(0) == 2 &&
                    setting->getSubItemText(0, 0) == uiText("UIN") &&
                    setting->getSubItemText(0, 1) ==
                        QString::fromUtf8(w.settings_.get("uin").c_str()),
                "settings use native label and value regions");
        w.chooseSetting("password");
        require(!list->isVisible() && w.editor_->isVisible(),
                "editor replaces native settings list");
        w.hide();
        w.update();
        require(list->isHidden() && !w.systemMenuVisible(),
                "background updates do not show a menu over the hidden editor");
        w.show();
        w.editorMenu();
        if (w.view().kind != View::Popup || !list->isVisible())
            fprintf(stderr,
                    "UI popup diagnostic: kind=%d context=%s editorHidden=%d editorVisible=%d "
                    "action=%s menu=%d listHidden=%d listVisible=%d parentVisible=%d locked=%d "
                    "rows=%u\n",
                    int(w.view().kind), w.view().context.c_str(), w.editor_->isHidden(),
                    w.editor_->isVisible(), w.editAction_.c_str(), w.systemMenuVisible(),
                    list->isHidden(), list->isVisible(), w.isVisible(), w.locked_,
                    unsigned(w.view().rows.size()));
        require(w.view().kind == View::Popup && list->isVisible(),
                "editor commands use bottom Motorola contextual popup");
        w.back();
        require(!list->isVisible() && w.editor_->isVisible(), "back restores original editor");
        w.finishEdit(false);
        w.finishSettings(false);
        w.showSettings("media");
        w.chooseSetting("video_kbps");
        int chosen = w.view().selected;
        require(list->isVisible() && list->currentItem() == chosen,
                "choice list retains the configured value selection");
        w.lock();
        require(!list->isVisible(), "PIN covers system menu");
        w.unlock();
        require(list->isVisible() && list->currentItem() == chosen,
                "unlock restores system menu selection");
        const QRect beforeNotice = list->geometry();
        w.info("menu notice");
        require(list->geometry() == beforeNotice && list->geometry().bottom() < w.height() - 26,
                "top notice preserves the full native list area above softkeys");
        w.notice_ = QString::null;
        View large(View::Files, QString::fromLatin1("Files"));
        for (unsigned i = 0; i < 120; ++i)
            large.rows.push_back(Row(QString::number(i), "back"));
        w.push(large);
        for (int i = 0; i < 100; ++i)
            w.key(KEYCODE_DOWN);
        require(w.view().selected == 100 && list->count() <= 32 &&
                    list->item(list->currentItem())->getSubItemText(0, 0) == "100",
                "large file list keeps bounded native rows and correct selection");
        for (int i = 0; i < 80; ++i)
            w.key(KEYCODE_UP);
        require(w.view().selected == 20 &&
                    list->item(list->currentItem())->getSubItemText(0, 0) == "20",
                "reverse navigation crosses native pages correctly");
        w.finishSettings(false);
        w.home();
        w.showSettings("media");
        require(list->isVisible() && list->count() < 32, "settings replace a large file page");
        setting = static_cast<ZSettingItem *>(list->firstItem());
        require(setting->getSubItemText(0, 0) == uiText("Фото: размер") &&
                    setting->getSubItemText(0, 1) == uiText("как в профиле моста"),
                "native settings preserve colon-containing label separately from value");
        w.finishSettings(false);
        w.home();
        require(!list->isVisible(), "returning to contacts removes menu overlay");
        w.lastActivity_ = 0;
        w.lightOn_ = false;
        w.hide();
        w.resume();
        w.tick();
        require(w.isVisible() && w.lightOn_ && w.lastActivity_ != 0,
                "restoring the dimmed application wakes light and resets idle time");
        w.noticeUntil_ = w.tickerUntil_ = 0;
        w.hide();
        require(!w.lightOn_, "background releases the backlight request");
        require(!w.timer_.isActive(), "hidden window without deadlines stops its clock");
        static_cast<Application *>(qApp)->slotRaise();
        require(w.isVisible() && w.lightOn_,
                "native application activation restores its main window");
        w.pending_[777] = "video";
        Event media;
        media.requestId = 777;
        media.path = "/state/downloaded.3gp";
        media.filename = "downloaded.3gp";
        w.hide();
        w.showMedia(media);
        require(!w.isVisible() && !w.player_.active() && w.loadedMediaReady_ &&
                    w.savedMediaPurpose_ == "video",
                "background video completion stays ready without opening a player window");
        w.pending_.erase(777);
        w.loadedMediaReady_ = false;
        w.playPath_.clear();
        w.savedMediaPurpose_.clear();
        w.notice_ = QString::null;
        w.resume();
    }

  public:
    static void run(Window &w) {
        fprintf(stderr, "UI BEGIN\n");
        fflush(stderr);
        w.timer_.stop();
        const char *requested = getenv("TMM_NATIVE_UI_SCENE");
        if (requested && std::string(requested) == "contacts-typing") {
            contactScene(w);
            fprintf(stderr, "UI PASS %u contact checks\n", checks);
            return;
        }
        checkForeground(w.platform_, w);
        checkVideoParent(w);
        std::string initialError;
        w.settings_.set("host", "127.0.0.1");
        w.settings_.set("uin", "123456");
        w.settings_.set("password", "dummy");
        w.settings_.set("psk", "test-code");
        w.settings_.setInt("auto_connect", 0);
        w.settings_.setInt("auto_reconnect", 0);
        w.settings_.setInt("encryption", 0);
        w.settings_.set("network", "system");
        menus(w);
        statusMenu(w);
        w.settings_.set("uin", "");
        w.mainMenu();
        w.activate(w.view().rows[0]);
        require(w.view().kind == View::SettingsPage && w.view().context == "account",
                "connect menu keeps missing account settings visible");
        w.finishSettings(false);
        w.settings_.set("uin", "123456");
        w.home();
        w.settings_.set("host", "");
        w.mainMenu();
        w.activate(w.view().rows[0]);
        require(w.connectionState_ == Event::Disconnected && w.view().kind == View::Text,
                "missing server stays in application with readable error");
        w.back();
        require(w.view().kind == View::SettingsPage && w.view().context == "network",
                "back from configuration error opens network settings");
        w.finishSettings(false);
        w.settings_.set("host", "127.0.0.1");
        w.home();
        // QEMU may deny creating an IPv4 socket before the connect fixture runs.
        const int testSocket = socket(AF_INET, SOCK_STREAM, 0);
        const QString networkError = QString::fromLatin1(strerror(testSocket < 0 ? errno : ECONNREFUSED));
        if (testSocket >= 0)
            close(testSocket);
        scheduleNetworkWorker(0);
        w.connectClient();
        runNetworkWorker();
        w.eventsReady();
        require(w.connectionState_ == Event::Disconnected &&
                    w.view().context == "connection-error" &&
                    w.view().rows[0].text.find(networkError) >= 0,
                "actual ARM network failure returns to UI without exiting");
        w.back();
        scheduleNetworkWorker(EAGAIN);
        w.connectClient();
        w.eventsReady();
        require(w.connectionState_ == Event::Disconnected && w.view().context == "connection-error",
                "worker creation failure remains readable");
        w.back();
        scheduleNetworkWorker(0);
        Event retry;
        retry.type = Event::State;
        retry.state = Event::Reconnecting;
        w.consume(retry);
        w.mainMenu();
        require(w.view().rows[0].action == "disconnect", "reconnecting menu offers cancellation");
        w.activate(w.view().rows[0]);
        require(w.connectionState_ == Event::Disconnected && w.manualDisconnect_ &&
                    w.view().context == "main-menu" && w.view().rows[0].action == "connect",
                "cancel reconnect keeps Java main menu with connect action");
        require(w.selectScope(), "test account scope");
        w.storage_->clearAllHistory(initialError);
        w.chats_.clear();
        w.contacts_.clear();
        w.settings_.set("lock_pin", "1234");
        w.settings_.set("sound_unlocked", "");
        w.settings_.set("vibration_unlocked", "0");
        w.settings_.set("typing_sound", "");
        w.settings_.set("external_preview", "0");
        w.settings_.setInt("history_count", 200);
        w.settings_.setInt("chat_messages", 15);
        w.settings_.setInt("use_groups", 1);
        w.settings_.setInt("auto_connect", 0);
        w.applySettings();
        Event roster;
        roster.type = Event::Roster;
        roster.flag = true;
        ContactRecord group;
        group.type = 1;
        group.groupId = 1;
        group.name = "Telegram";
        roster.contacts.push_back(group);
        ContactRecord a;
        a.uin = 1000001;
        a.name = "Alice";
        a.groupId = 1;
        a.type = 0;
        a.inRoster = true;
        roster.contacts.push_back(a);
        w.home();
        w.consume(roster);
        require(w.contact(a.uin) && w.contact(a.uin)->name == "Alice", "initial roster");
        require(w.collapsed_["Telegram"] && w.view().rows.size() == 1 &&
                    w.view().rows[0].action == "group-toggle:Telegram",
                "initial contact groups start collapsed");
        ZListBox *rosterList = w.systemMenu_->list();
        require(!rosterList->isVisible() && !w.systemMenuVisible(),
                "Java contact tree owns the visible roster");
        QKeyEvent chooseGroup(QEvent::KeyPress, KEYCODE_CENTER_SELECT, 0, 0);
        QApplication::sendEvent(&w, &chooseGroup);
        require(!w.collapsed_["Telegram"] && w.view().rows.size() == 2,
                "collapsed group opens on selection");
        Event incremental;
        incremental.type = Event::Roster;
        ContactRecord b = a;
        b.uin = 1000002;
        b.name = "Bob";
        incremental.contacts.push_back(b);
        w.consume(incremental);
        require(w.contact(a.uin) && w.contact(b.uin), "incremental roster preserves existing");
        require(!w.collapsed_["Telegram"] && w.view().rows.size() == 3,
                "roster refresh preserves an opened group");
        rosterSprite(w, w.statusIcons_, 6);
        typingIndicator(w, a.uin, b.uin);
        w.view().selected = 2;
        w.update();
        Event buddyStatus(Event::Presence);
        buddyStatus.uin = b.uin;
        buddyStatus.status = 0;
        w.consume(buddyStatus);
        require(w.view().rows[1].uin == b.uin && w.view().selected == 1,
                "status reorder preserves the contact under the cursor");
        rosterSprite(w, w.statusIcons_, 7);
        const unsigned rosterRevision = w.systemMenu_->revision();
        w.consume(buddyStatus);
        require(w.systemMenu_->revision() == rosterRevision,
                "unchanged presence reuses the native roster without repaint rebuild");
        w.hide();
        buddyStatus.status = 0xffffffffU;
        w.consume(buddyStatus);
        require(w.rosterDirty_ && w.view().rows[1].uin == b.uin,
                "background presence defers native roster work");
        w.resume();
        require(!w.rosterDirty_ && w.view().rows[w.view().selected].uin == b.uin,
                "foreground flush preserves the selected contact");
        w.view().selected = 0;
        w.update();
        QKeyEvent up(QEvent::KeyPress, KEYCODE_UP, 0, 0);
        QApplication::sendEvent(&w, &up);
        require(w.view().selected == 0,
                "native roster keeps its first-row navigation boundary");
        Event online;
        online.type = Event::State;
        online.state = Event::Online;
        w.consume(online);
        require(w.collapsed_["Telegram"] && w.view().rows.size() == 1,
                "a new login folds contact groups again");
        w.connectionState_ = Event::Disconnected; // Fixture does not create a real session.
        require(w.statusIcons_.width() == 224 && w.statusIcons_.height() == 16 &&
                    statusIcon(0) == 7 && statusIcon(0xffffffffU) == 6 && statusIcon(0x100) == 3 &&
                    statusIcon(2) == 2 && statusIcon(4) == 4 && statusIcon(0x13) == 2 &&
                    statusIcon(0x05) == 4 && statusIcon(0x2001) == 12,
                "Java daisy atlas and raw OSCAR status priorities");
        require(w.status(0x13) == uiText("Не беспокоить") &&
                    w.status(0x05) == uiText("Недоступен") &&
                    w.status(0x200) == uiText("Сеть недоступна"),
                "status labels agree with Java daisy priority");
        ContactRecord privacy;
        privacy.type = 14;
        privacy.uin = a.uin;
        incremental.contacts.clear();
        incremental.contacts.push_back(privacy);
        w.consume(incremental);
        require(w.contact(a.uin)->name == "Alice" && w.contact(a.uin)->privacy == 4,
                "privacy row preserves contact name");
        Event presence;
        presence.type = Event::Presence;
        presence.uin = a.uin;
        presence.status = 0x100;
        w.consume(presence);
        require(w.contact(a.uin)->status == 0x100, "network unavailable preserved");
        w.home();
        w.startedAt_ = 0;
        w.lastAlert_ = 0;
        w.incoming(message(a.uin, 1, true));
        require(w.unread() == 1 && w.lastAlert_ == 0,
                "silent arrival keeps unread without burst gate");
        require(w.messageIcons_.width() == 96 && w.messageIcons_.height() == 16 &&
                    w.view().rows.size() == 2 && w.view().rows[0].uin == a.uin &&
                    w.view().rows[0].value == 1 && groupIndex(w, "Telegram") == 1 &&
                    w.view().rows[1].value == 1 && w.collapsed_["Telegram"],
                "silent delivery pins the chat and marks its collapsed group");
        rosterSprite(w, w.messageIcons_, 0);
        w.incoming(message(a.uin, 2, false));
        require(w.unread() == 2 && w.lastAlert_ != 0, "next normal arrival alerts");
        w.incoming(message(a.uin, 2, false));
        require(w.unread() == 2, "duplicate delivery not recounted");
        MessageRecord part1 = message(a.uin, 71, true), part2 = part1;
        part2.cookie = 72;
        part1.text = part2.text = "repeated text piece";
        size_t before = w.chats_[a.uin].messages.size();
        w.incoming(part1);
        w.incoming(part2);
        require(w.chats_[a.uin].messages.size() == before + 2,
                "split identical text distinct cookies preserved");
        w.incoming(part2);
        require(w.chats_[a.uin].messages.size() == before + 2, "same cookie duplicate rejected");
        MessageRecord seed = part1;
        seed.cookie = 0;
        w.incoming(seed);
        require(w.chats_[a.uin].messages.size() == before + 2,
                "native id fallback dedups exact history seed");
        seed.text = "different piece";
        w.incoming(seed);
        require(w.chats_[a.uin].messages.size() == before + 3,
                "native id fallback preserves distinct text");
        notificationPolicy(w, a.uin);
        w.activate(w.view().rows[groupIndex(w, "Telegram")]);
        require(w.view().rows.size() == 4 && w.view().rows[0].uin == a.uin &&
                    groupIndex(w, "Telegram") == 1 && w.view().rows[2].uin == a.uin &&
                    w.view().rows[3].uin == b.uin && w.view().rows[0].value == w.unread() &&
                    w.view().rows[2].value == w.chats_[a.uin].unread,
                "expanding a group reveals its unread chat first and keeps its global shortcut");
        rosterSprite(w, w.messageIcons_, 0);
        w.openChat(a.uin);
        require(w.chats_[a.uin].unread == 0 && w.view().kind == View::Chat,
                "opening chat clears unread");
        rosterSorting(w, a.uin, b.uin);
        w.lock();
        w.incoming(message(a.uin, 301, true));
        require(w.chats_[a.uin].unread == 1, "message in covered chat stays unread behind PIN");
        w.unlock();
        require(w.chats_[a.uin].unread == 0, "unlocking visible chat clears its unread marker");
        w.hide();
        w.incoming(message(a.uin, 302, true));
        require(w.chats_[a.uin].unread == 1, "background chat keeps unread marker");
        w.resume();
        require(w.chats_[a.uin].unread == 0, "foreground chat clears the unread marker");
        w.chatMenu();
        w.incoming(message(a.uin, 303, true));
        require(w.chats_[a.uin].unread == 1, "chat menu retains the unread marker until dismissed");
        w.back();
        require(w.chats_[a.uin].unread == 0, "returning from a menu marks the visible chat read");
        w.key(KEYCODE_RSK);
        bool camera = false, attachments = false;
        for (size_t i = 0; i < w.view().rows.size(); ++i) {
            camera = camera || w.view().rows[i].action == "capture-photo";
            attachments = attachments || w.view().rows[i].action == "attachments";
        }
        require(w.view().kind == View::Popup && camera && !attachments && w.view().uin == a.uin &&
                    w.view().selected == int(w.view().rows.size()) - 1,
                "chat uses Java bottom popup with direct camera action for recipient");
        w.back();
        w.edit(QString::fromLatin1("Message"), "message", "Draft survives PIN", a.uin);
        require(w.editor_->text() == "Draft survives PIN", "native editor draft");
        w.incoming(message(a.uin, 3301, true));
        require(w.chats_[a.uin].unread == 1, "editor covers incoming message in the same chat");
        w.minimize();
        w.incoming(message(a.uin, 3302, true));
        w.resume();
        require(w.editor_->isVisible() && w.chats_[a.uin].unread == 2,
                "raising the editor keeps both unread messages");
        w.editorMenu();
        w.incoming(message(a.uin, 3303, true));
        w.back();
        require(w.editor_->isVisible() && w.chats_[a.uin].unread == 3,
                "back from editor popup still covers the chat");
        w.flipChanged(true);
        w.flipChanged(false);
        require(w.chats_[a.uin].unread == 3, "opening lid returns to editor without reading chat");
        QApplication::sendPostedEvents();
        fprintf(stderr, "INPUT layout: visible=%d editor=%d,%d %dx%d indicator=%d,%d %dx%d\n",
                w.inputIndicator_->isVisible(), w.editor_->x(), w.editor_->y(), w.editor_->width(),
                w.editor_->height(), w.inputIndicator_->x(), w.inputIndicator_->y(),
                w.inputIndicator_->width(), w.inputIndicator_->height());
        require(w.inputIndicator_->isVisible() &&
                    w.editor_->y() >= w.inputIndicator_->geometry().bottom(),
                "native input indicator has a separate visible row");
        checkInputIndicator(*w.inputIndicator_);
        checkPaint(w, "editor parent");
        w.lock();
        require(w.locked_ && !w.editor_->isVisible(), "PIN hides native editor");
        require(!w.inputIndicator_->isVisible(), "PIN hides input status");
        checkPaint(w, "PIN");
        require(!w.splashLogo_.isNull(),
                "TeleMotoMax splash icon is available in the native package");
        w.key(KEYCODE_9);
        w.key(KEYCODE_9);
        w.key(KEYCODE_9);
        w.key(KEYCODE_9);
        require(w.locked_ && w.pinWrong_ && w.pin_.isEmpty(),
                "wrong PIN remains in the protected prompt");
        w.key(KEYCODE_1);
        w.key(KEYCODE_2);
        w.key(KEYCODE_STAR);
        require(!w.pinWrong_ && w.pin_ == "1", "Java star deletes a PIN digit and clears error");
        w.key(KEYCODE_LSK);
        require(w.locked_ && w.pin_.isEmpty(), "PIN Back clears input without unlocking");
        w.minimize();
        require(!w.isVisible() && w.locked_, "minimize preserves PIN lock");
        w.platform_.requestForeground();
        require(w.isVisible() && w.locked_, "restore preserves PIN lock");
        w.key(KEYCODE_1);
        w.key(KEYCODE_2);
        w.key(KEYCODE_3);
        w.key(KEYCODE_4);
        require(!w.locked_ && w.editor_->isVisible() && w.editor_->text() == "Draft survives PIN",
                "PIN restores same editor and draft");
        require(w.chats_[a.uin].unread == 3, "restoring editor after PIN keeps unread messages");
        w.finishEdit(false);
        require(w.chats_[a.uin].unread == 0, "closing editor reveals and reads the chat");
        w.edit(QString::fromLatin1("Message"), "message", "", a.uin);
        w.incoming(message(a.uin, 3304, true));
        w.minimize();
        w.lock();
        w.resume();
        w.unlock();
        require(w.editor_->isVisible() && w.chats_[a.uin].unread == 1,
                "locking a hidden window restores the editor before testing chat visibility");
        w.finishEdit(true);
        require(w.chats_[a.uin].unread == 0, "confirming editor returns to readable chat");
        w.edit(QString::fromLatin1("Message"), "message", "Draft survives PIN", a.uin);
        w.finishEdit(false);
        w.settings_.set("lock_pin", "");
        w.lock();
        w.key(KEYCODE_1);
        require(w.locked_, "without PIN only hash unlocks");
        w.key(KEYCODE_POUND);
        require(!w.locked_, "Java hash unlock remains available without PIN");
        w.settings_.set("lock_pin", "1234");
        require(!w.inputIndicator_->isVisible(), "closing editor hides input status");
        require(w.storage_->loadDraft(a.uin) == "Draft survives PIN", "cancel preserves draft");
        w.showSettings("account");
        w.chooseSetting("password");
        require(w.editSecret_ && w.editor_->echoMode() == ZMultiLineEdit::Password &&
                    w.editor_->getInputField()->getType() == ZKbInputField::FIELD_TYPE_PASSWORD,
                "password uses native secret field semantics, not only masking");
        const QString dummyPassword = QString::fromUtf8(" Abc9é ");
        w.editor_->setText(dummyPassword);
        w.editor_->setCursorPosition(0, 3);
        w.editorMenu();
        bool exposesPassword = false;
        for (size_t i = 0; i < w.view().rows.size(); ++i)
            exposesPassword = exposesPassword || w.view().rows[i].action == "editor-copy" ||
                              w.view().rows[i].action == "editor-copy-all" ||
                              w.view().rows[i].action == "editor-cut";
        require(w.view().kind == View::Popup && !exposesPassword,
                "secret editor popup does not copy or cut password text");
        w.back();
        int line = -1, column = -1;
        w.editor_->getCursorPosition(&line, &column);
        require(w.editor_->isVisible() && w.editor_->echoMode() == ZMultiLineEdit::Password &&
                    w.editor_->text() == dummyPassword && line == 0 && column == 3 &&
                    w.editor_->getInputField()->getType() == ZKbInputField::FIELD_TYPE_PASSWORD,
                "password popup round trip preserves text, cursor and native input rules");
        w.suspend();
        w.resume();
        require(w.editor_->echoMode() == ZMultiLineEdit::Password,
                "background keeps password masked");
        w.flipChanged(true);
        w.flipChanged(false);
        require(w.editor_->echoMode() == ZMultiLineEdit::Password,
                "closing the flip keeps password masked");
        w.lock();
        w.unlock();
        require(w.editor_->echoMode() == ZMultiLineEdit::Password &&
                    w.editor_->text() == dummyPassword,
                "PIN preserves masked password and its text");
        w.finishEdit(true);
        require(w.settingsDraft_.get("password") == std::string(dummyPassword.utf8()) &&
                    w.settings_.get("password") != std::string(dummyPassword.utf8()),
                "account password edits stay in the settings draft until Save");
        w.finishSettings(true);
        Settings reloaded;
        require(reloaded.load(w.settings_.path(), initialError) &&
                    reloaded.get("password") == std::string(dummyPassword.utf8()),
                "saved account password preserves case, spaces and UTF-8 after reload");
        w.showSettings("account");
        w.chooseSetting("password");
        require(w.editor_->text() == dummyPassword &&
                    w.editor_->echoMode() == ZMultiLineEdit::Password,
                "reopening password starts masked with the exact saved value");
        w.finishEdit(false);
        w.finishSettings(false);
        w.openChat(a.uin);
        w.edit(QString::fromLatin1("Message"), "message", "Before ", a.uin);
        require(!w.editSecret_ &&
                    w.editor_->getInputField()->getType() == ZKbInputField::FIELD_TYPE_REGULAR &&
                    w.editor_->getInputField()->getOptions() == 0,
                "ordinary editor restores regular input rules after a password");
        w.editorMenu();
        require(w.view().rows[0].action != "editor-secret",
                "ordinary editor has no password visibility command");
        w.activate(Row(QString::null, "smileys"));
        w.activate(Row(QString::null, "insert::)"));
        require(w.editor_->isVisible() && w.editor_->text().find(":)") >= 0 &&
                    w.stack_.size() == w.editDepth_,
                "insert returns to original editor");
        w.finishEdit(false);
        MessageRecord longMessage = message(a.uin, 3, true);
        longMessage.text = std::string(5000, 'x');
        w.incoming(longMessage);
        w.view().selected = w.view().rows.size() - 1;
        w.key(KEYCODE_DOWN);
        require(w.view().scroll > 0, "long message scrolls within selected row");
        w.key(KEYCODE_UP);
        require(w.view().scroll == 0, "long message scrolls back");
        w.home();
        for (unsigned i = 10; i < 25; ++i)
            w.incoming(message(1000000 + i, i, true));
        unsigned loaded = 0;
        for (std::map<uint32_t, ChatState>::iterator i = w.chats_.begin(); i != w.chats_.end(); ++i)
            if (i->second.loaded)
                ++loaded;
        require(loaded >= 15 && w.unread() >= 15, "unread chats remain in RAM");
        for (unsigned i = 10; i < 25; ++i)
            require(!w.chats_[1000000 + i].messages.empty(), "unread text retained");
        w.settings_.setInt("history_count", 0);
        w.applySettings();
        for (unsigned i = 30; i < 45; ++i)
            w.incoming(message(1000000 + i, i, true));
        require(!w.chats_[1000030].messages.empty(), "history off does not evict unread");
        w.settings_.setInt("history_count", 200);
        w.applySettings();
        for (std::map<uint32_t, ChatState>::iterator i = w.chats_.begin(); i != w.chats_.end(); ++i)
            i->second.unread = 0;
        w.trimChats();
        loaded = 0;
        for (std::map<uint32_t, ChatState>::iterator i = w.chats_.begin(); i != w.chats_.end(); ++i)
            if (i->second.loaded)
                ++loaded;
        require(loaded <= 8, "read chat cache bounded");
        MessageRecord outgoing = message(1000024, 100, true);
        outgoing.outgoing = true;
        w.incoming(outgoing);
        w.chats_[outgoing.uin].messages.clear();
        w.chats_[outgoing.uin].loaded = false;
        Event receipt;
        receipt.type = Event::Receipt;
        receipt.uin = outgoing.uin;
        receipt.cookie = outgoing.cookie;
        receipt.delivery = 2;
        receipt.nativeId = std::string(8, 'r');
        w.consume(receipt);
        std::vector<MessageRecord> saved;
        require(w.storage_->loadHistory(outgoing.uin, saved, 200) && !saved.empty() &&
                    saved.back().delivery == 2 && saved.back().nativeId == receipt.nativeId,
                "receipt updates evicted disk history");
        w.showSettings("media");
        require(w.view().rows.size() > 8, "media settings listed");
        w.chooseSetting("video_kbps");
        require(w.view().kind == View::Choice && w.view().rows.size() > 4, "media uses choices");
        w.back();
        w.finishSettings(false);
        w.home();
        w.activate(Row(QString::null, "settings"));
        w.activate(Row(QString::null, "settings:network"));
        require(w.view().rows.size() > 2 && w.view().rows[1].action == "field:port" &&
                    w.view().rows[2].action == "field:ignore_bos",
                "Network shows the BOS override after Port");
        w.activate(Row(w.view().rows[2]));
        require(w.settingsDraft_.getBool("ignore_bos") && !w.settings_.getBool("ignore_bos"),
                "BOS override is staged in Network");
        w.finishSettings(false);
        require(!w.settings_.getBool("ignore_bos"), "Back discards BOS override");
        w.activate(Row(QString::null, "settings:network"));
        w.chooseSetting("ignore_bos");
        w.chooseSetting("encryption");
        require(w.settingsDraft_.getBool("encryption") && !w.settings_.getBool("encryption"),
                "network toggle remains staged until Save");
        w.finishSettings(true);
        require(w.settings_.getBool("encryption"), "saved network setting persists");
        require(reloaded.load(w.settings_.path(), initialError) && reloaded.getBool("ignore_bos"),
                "BOS override survives a settings reload");
        w.settings_.set("language", "en");
        w.applySettings();
        require(uiText("Настройки") == "Settings", "English UI translation");
        require(uiText("Игнорировать адрес BOS") == "Ignore BOS address",
                "English BOS setting label");
        w.settings_.set("language", "ru");
        w.applySettings();
        w.quiet_.push_back(a.uin);
        w.quoteId_ = std::string(8, 'q');
        w.pending_[991] = "history";
        w.settings_.set("uin", "4295090752");
        require(!w.selectScope() && w.contacts_.empty() && w.chats_.empty() && w.quiet_.empty() &&
                    w.quoteId_.empty() && w.pending_.empty() && w.storage_->accountDir().empty(),
                "invalid account clears previous private scope");
        w.settings_.set("uin", "123456");
        require(w.selectScope(), "valid account restored");
        MessageRecord glyph = message(a.uin, 250, true);
        glyph.outgoing = true;
        glyph.delivery = 2;
        glyph.text = ":) *IN_LOVE*";
        QString safe = w.messageText(glyph);
        require(safe.find(QString::fromUtf8("✓")) < 0 && safe.find(QString::fromUtf8("↗")) < 0 &&
                    safe.find(QString::fromUtf8("☺")) < 0 && safe.find(":)") >= 0,
                "message icons independent of unsupported font glyphs");
        manualDisconnect(w);
        allChatsProbe(w);
        connectionSplash(w);
        // End on a readable fixture scene for visual inspection; no network request.
        w.contacts_.clear();
        w.chats_.clear();
        ContactRecord demo = a;
        demo.name = "Сергей";
        demo.group = "Telegram";
        demo.status = 0;
        w.contacts_.push_back(demo);
        demo = b;
        demo.name = "MOTOZINE";
        demo.group = "Telegram/Каналы";
        demo.groupId = 2;
        demo.status = 0x100;
        w.contacts_.push_back(demo);
        demo.uin = 1000003;
        demo.name = "Мария";
        demo.group = "MAX";
        demo.groupId = 3;
        demo.status = 0;
        w.contacts_.push_back(demo);
        MessageRecord demoMessage = message(a.uin, 200, true);
        demoMessage.senderName = "Сергей";
        demoMessage.text = "Привет! Как работает новая версия на V8?";
        w.chats_[a.uin].messages.push_back(demoMessage);
        demoMessage = message(a.uin, 201, true);
        demoMessage.outgoing = true;
        demoMessage.delivery = 2;
        demoMessage.text = "Привет! Чаты, история и цитирование уже проверены.";
        w.chats_[a.uin].messages.push_back(demoMessage);
        demoMessage = message(a.uin, 202, true);
        demoMessage.senderName = "Сергей";
        demoMessage.text = "Отлично, отправляю видео.";
        demoMessage.kind = 2;
        w.chats_[a.uin].messages.push_back(demoMessage);
        w.chats_[a.uin].loaded = true;
        w.chats_[a.uin].unread = 2;
        w.chats_[b.uin].unread = 5;
        const char *scene = getenv("TMM_NATIVE_UI_SCENE");
        std::string selectedScene = scene ? scene : "chat";
        w.home();
        if (selectedScene == "settings")
            w.showSettings("media");
        else if (selectedScene != "roster")
            w.openChat(a.uin);
        w.notice_ = QString::null;
        w.noticeUntil_ = 0;
        w.resize(240, 320);
        w.show();
        w.repaint();
        checkPaint(w, "chat");
        const unsigned char *buffer = w.frame_.scanLine(0);
        for (unsigned i = 0; i < 12; ++i) {
            w.key(i % 2 ? KEYCODE_UP : KEYCODE_DOWN);
            checkPaint(w, "navigation");
            require(w.frame_.scanLine(0) == buffer, "frame buffer reused");
        }
        w.mainMenu();
        checkPaint(w, "menu");
        w.showSettings("media");
        w.chooseSetting("video_kbps");
        checkPaint(w, "choice");
        w.resize(240, 280);
        checkPaint(w, "resized");
        require(w.frame_.size() == w.size(), "buffer follows window resize");
        w.resize(240, 320);
        w.home();
        w.openChat(a.uin);
        if (selectedScene == "menu")
            w.mainMenu();
        else if (selectedScene == "status-menu") {
            w.mainMenu();
            w.activate(Row(QString::null, "status"));
        } else if (selectedScene == "pin" || selectedScene == "pin-error" ||
                   selectedScene == "lock") {
            w.settings_.set("lock_pin", selectedScene == "lock" ? "" : "1234");
            w.lock();
            if (selectedScene == "pin-error") {
                w.key(KEYCODE_9);
                w.key(KEYCODE_9);
                w.key(KEYCODE_9);
                w.key(KEYCODE_9);
            } else if (selectedScene == "pin") {
                w.key(KEYCODE_1);
                w.key(KEYCODE_2);
            }
        } else if (selectedScene == "connection" || selectedScene == "connection-large") {
            w.home();
            w.connectionState_ = Event::Connecting;
            w.connectionProgress_ = 65;
            w.connectionStage_ = uiText("Определение адреса сервера");
            if (selectedScene == "connection-large") {
                QFont large = w.font();
                large.setPointSize(24);
                w.setFont(large);
                w.connectionStage_ = uiText("Соединение и защита TMME");
            }
            w.update();
            require(!w.systemMenuVisible() && !w.systemMenu_->list()->isVisible(),
                    "connection splash hides the roster widget");
        } else if (selectedScene == "statuses") {
            w.collapsed_["Telegram"] = w.collapsed_["Telegram/Каналы"] = w.collapsed_["MAX"] =
                false;
            w.home();
            bool nested = false;
            for (unsigned i = 0; i < w.view().rows.size(); ++i)
                if (w.view().rows[i].action == "group-toggle:Telegram/Каналы") {
                    nested = true;
                    require(
                        !w.systemMenuVisible() && !w.collapsed_["Telegram"],
                        "Java roster exposes the nested group inside its open parent");
                }
            require(nested, "native roster keeps the nested Telegram group");
        } else if (selectedScene == "settings") {
            w.settings_.set("photo_size", "176x220");
            w.settings_.set("photo_kb", "20");
            w.showSettings("media");
        } else if (selectedScene == "choice") {
            w.showSettings("media");
            w.chooseSetting("video_kbps");
        } else if (selectedScene == "editor") {
            w.edit(QString::fromUtf8("Сообщение"), "message", "Привет! Проверка языка ввода.",
                   a.uin);
            checkInputIndicator(*w.inputIndicator_);
        }
        fprintf(stderr, "PAINT buffer=%d bytes\n", w.frame_.bytesPerLine() * w.frame_.height());
        fprintf(stderr, "UI PASS %u checks\n", checks);
    }
};
unsigned UiProbe::checks = 0;
} // namespace tmm
int main(int argc, char **argv) {
    tmm::Application app(argc, argv, QApplication::GuiServer);
    chdir("/work"); // Packaged assets copied to the runner's read-only build mount.
    UTIL_SetPowerOnHandleStatus(10);
    UTIL_SetFlipStatus(SYSTEM_FLIP_OPEN);
    UTIL_SetKeypadLockStatus(false);
    const char *data = getenv("TMM_NATIVE_UI_TEST_DATA");
    std::string dir = data && *data ? data : "/state/data";
    std::string error;
    if (!tmm::ensureDirectory(dir, error)) {
        fprintf(stderr, "%s\n", error.c_str());
        return 1;
    }
    tmm::Window window(dir);
    app.setMainWidget(&window);
    window.resize(240, 320);
    window.show();
    app.processEvents();
    tmm::UiProbe::run(window);
    QTimer::singleShot(1500, &app, SLOT(quit()));
    return app.exec();
}
