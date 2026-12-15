#ifndef TMM_NATIVE_WINDOW_H
#define TMM_NATIVE_WINDOW_H
#include <qwidget.h>
#include <qstring.h>
#include <qtimer.h>
#include <qpixmap.h>
#include <qsocketnotifier.h>
#include "client.h"
#include "settings.h"
#include "platform.h"
#include "media.h"
#include "capture.h"
#include "media_cache.h"
#include "chat_layout.h"
#include <map>
#include <set>
#include <vector>
#include <time.h>
class ZMultiLineEdit;
namespace tmm {
class Storage;
class UiProbe;
class InputIndicator;
class SystemMenu;
class SystemChrome;
struct Row {
    QString text;
    std::string action;
    uint32_t uin;
    unsigned value;
    int rosterIndex;
    bool pinnedUnread;
    Row(const QString &t = QString::null, const std::string &a = "", uint32_t u = 0, unsigned v = 0)
        : text(t), action(a), uin(u), value(v), rosterIndex(-1), pinnedUnread(false) {}
};
struct View {
    enum Kind {
        Roster,
        Chat,
        History,
        Menu,
        Popup,
        SettingsPage,
        Choice,
        Files,
        Text,
        Picture,
        Player,
        Templates,
        Transfer,
        AttachmentReview,
        Recording
    };
    Kind kind;
    QString title;
    QString details, status;
    std::string context, directory;
    uint32_t uin, request, offset;
    int selected, top, scroll;
    bool more;
    uint64_t bytes, total;
    std::vector<Row> rows;
    std::vector<MessageRecord> messages;
    View(Kind k = Menu, const QString &t = QString::null)
        : kind(k), title(t), uin(0), request(0), offset(0), selected(0), top(0), scroll(0),
          more(false), bytes(0), total(0) {}
};
struct ChatState {
    std::vector<MessageRecord> messages;
    unsigned unread, historyRequest, historyOffset, historyBoundary;
    unsigned long stamp;
    bool loaded, historyStarted, historyMore, historyLoaded, historyQueued;
    ChatState()
        : unread(0), historyRequest(0), historyOffset(0), historyBoundary(0),
          stamp(0), loaded(false), historyStarted(false), historyMore(false), historyLoaded(false),
          historyQueued(false) {}
};
struct ReplyContext {
    QString preview;
    std::string nativeId;
};
struct EditorState {
    ReplyContext reply;
    QString title, text;
    std::string action, key;
    uint32_t uin;
    unsigned depth;
    bool secret;
    int maximum, cursorParagraph, cursorIndex;
};
class Window : public QWidget {
    Q_OBJECT
  public:
    explicit Window(const std::string &dataDirectory);
    ~Window();
    void showConfigured();
    void saveState();
    void suspend();
    void resume();
    bool cameraOnCover() const {
        return closed_ && capture_.coverActive();
    }

  protected:
    void paintEvent(QPaintEvent *);
    void keyPressEvent(QKeyEvent *);
    void resizeEvent(QResizeEvent *);
    void closeEvent(QCloseEvent *);
    void showEvent(QShowEvent *);
    void hideEvent(QHideEvent *);
    bool eventFilter(QObject *, QEvent *);
  private slots:
    void eventsReady();
    void activationReady();
    void tick();
    void flipChanged(bool closed);
    void platformError(const QString &);
    void notificationTimedOut();
    void captureReady(const QString &, const QString &);
    void captureError(const QString &);
    void captureCancelled();
    void videoDialogClosed();
    void mediaFinished();
    void mediaReturn();
    void mediaPosition(unsigned int, unsigned int);
    void editorChanged();
    void inputStateChanged(int, bool);
    void systemThemeChanged();

  private:
    friend class UiProbe;
    Client client_;
    Settings settings_;
    Settings settingsDraft_;
    Storage *storage_;
    Platform platform_;
    MediaController player_;
    CaptureController capture_;
    MediaCache mediaCache_;
    QSocketNotifier *notifier_;
    QTimer timer_;
    unsigned long timerDue_;
    bool rosterDirty_, drainingEvents_;
    void scheduleTick();
    void releaseLight();
    void rosterChanged();
    void flushRoster();
    ZMultiLineEdit *editor_;
    InputIndicator *inputIndicator_;
    SystemMenu *systemMenu_;
    SystemChrome *systemChrome_;
    ReplyContext reply_;
    std::string data_, editAction_, editKey_, pendingFileAction_, playPath_, downloadName_,
        quoteId_, quoteText_, videoToken_, receivedPath_, receivedName_, settingsSection_;
    uint32_t editUin_, quoteUin_, captureUin_, pickUin_, videoUin_, videoSegment_, outgoingRequest_;
    unsigned connectionState_, captureKind_, pickKind_, playPosition_, playDuration_, generation_,
        editDepth_, connectionProgress_, settingsDepth_;
    bool loadedMediaReady_, editSecret_, captureOwned_, receivedDeferred_;
    bool connectionErrorShown_, settingsEditing_, resetComplete_;
    bool locked_, closed_, editorWasVisible_, silent_, paused_, manualDisconnect_, lightOn_,
        pinWrong_, mediaFullScreen_;
    unsigned long closedAt_, startedAt_, lastAlert_, lastActivity_, typingSentAt_;
    QString pin_, notice_, ticker_, editTitle_, connectionStage_;
    unsigned long noticeUntil_, tickerUntil_, indicatorsAt_;
    time_t splashMinute_;
    int pictureZoom_, pictureRotation_;
    QPixmap picture_, frame_, statusIcons_, messageIcons_, popupBackdrop_, infoAvatar_, splashLogo_;
    uint32_t infoAvatarUin_;
    std::vector<ContactRecord> contacts_;
    // Positions from the latest SSI roster. Search/identity results may be appended later.
    std::map<uint32_t, size_t> rosterContacts_;
    std::map<uint32_t, ChatState> chats_;
    std::multimap<uint32_t, std::string> recoveredCircles_;
    std::set<uint32_t> typingPeers_;
    std::vector<View> stack_;
    std::vector<EditorState> editorParents_;
    std::map<std::string, bool> collapsed_;
    std::vector<std::string> log_;
    std::vector<uint32_t> quiet_, openChatOrder_;
    std::string capturePath_, savedMediaPurpose_, managedMediaPath_;
    std::map<uint32_t, std::string> pending_;
    std::map<uint32_t, std::string> mediaRequests_;
    std::map<uint32_t, uint32_t> pendingUin_;
    View &view();
    const View &view() const;
    bool fullScreenMedia() const;
    void syncVideoVisibility();
    void playerMenu();
    void push(const View &);
    void back();
    void home();
    void mainMenu();
    void contactMenu(uint32_t);
    void chatMenu();
    void messageMenu();
    void contactListMenu();
    void settingsMenu();
    void showSettings(const std::string &);
    void chooseSetting(const std::string &);
    void commitSetting(const std::string &, const std::string &);
    QColor bodyColor(unsigned role) const;
    QFont chatFont() const;
    void applySettings();
    void updateSystemStatusIcon();
    void activate(const Row &);
    bool activateJavaMenu(const Row &);
    bool consumeJavaMenu(const Event &);
    void continueJavaPrivacySave();
    bool activateSettings(const Row &);
    bool activateMedia(const Row &, const MessageRecord *);
    bool mediaKey(int);
    bool javaKey(int);
    void startVoiceRecording();
    void beginCapture(unsigned, uint32_t);
    void finishSettings(bool);
    bool settingsPageActive() const;
    void showHotkeys();
    void templateMenu(bool);
    void activateSelected();
    void key(int);
    void rebuildRoster();
    void rebuildChat();
    void rebuildChat(View &, bool followNew);
    void openChat(uint32_t, bool preload = true);
    void requestLastMessage(uint32_t);
    void resetServerHistory();
    void requestChatHistory(uint32_t id);
    void history(bool server, bool more = false);
    void showHistory(View &);
    void search(bool all = false, bool more = false);
    void showResults(const Event &);
    void refreshAllChats(View &, const Event *page = 0);
    void showInfo(const Event &);
    void phonebookPage(uint32_t offset);
    void showPhonebook(const Event &);
    void phoneActions(const QString &name, const std::string &number);
    size_t contactPosition(uint32_t) const;
    ContactRecord *contact(uint32_t);
    const MessageRecord *selectedMessage() const;
    void edit(const QString &, const std::string &, const std::string &, uint32_t uin = 0,
              bool secret = false, int maximum = 4096, const ReplyContext &reply = ReplyContext());
    void finishEdit(bool accept);
    void editorMenu();
    void layoutEditor();
    void showTemplates(bool insert);
    void saveDraft();
    void confirm(const QString &, const std::string &, uint32_t uin = 0, unsigned value = 0);
    void showText(const QString &, const QString &);
    void info(const QString &);
    void note(const std::string &);
    void connectClient();
    void disconnectClient();
    bool selectScope();
    bool send(Command);
    void consume(const Event &);
    void incoming(const MessageRecord &);
    void notify(const MessageRecord &);
    void trimChats();
    void quietToggle(uint32_t, bool);
    void lock();
    void unlock();
    void minimize();
    void requestExit();
    void files(const std::string &, const std::string &);
    void loadFiles();
    void requestMedia(unsigned kind, const MessageRecord *, unsigned photoIndex = 0);
    bool openCachedMedia(const Command &, const std::string &purpose);
    void showMedia(const Event &);
    void nextVideo();
    void play(const std::string &, bool audioOnly = false, bool preview = false);
    void openUrl(const std::string &);
    void openDeferredMedia();
    void upload(const std::string &, unsigned, uint32_t);
    void attachmentMenu(uint32_t);
    void reviewAttachment(const std::string &, unsigned, uint32_t, bool, bool recovered = false);
    void restoreCircle(uint32_t, bool legacy);
    void showAttachmentReview();
    void discardAttachment(bool keepCircle = false);
    void previewAttachment();
    void completeAttachment(bool, const QString &);
    void retireTransfers();
    void removeTransfer(uint32_t);
    void showTransfer(uint32_t, uint32_t, const QString &, const QString &, bool upload);
    bool showPicture(const std::string &, const QString &, const std::string &context = "");
    bool connectionProgressVisible() const;
    void drawPlayer(QPainter &);
    void drawSplash(QPainter &);
    void drawProgress(QPainter &, const QString &, const QString &, uint64_t, uint64_t);
    void drawAttachmentDetails(QPainter &);
    void copy(const QString &);
    QString copied() const;
    void hotkey(int);
    void settingsChanged();
    unsigned unread() const;
    bool chatVisible() const;
    void markVisibleChatRead();
    QString name(uint32_t) const;
    QString status(uint32_t) const;
    QString messageText(const MessageRecord &) const;
    QString messageText(const MessageRecord &, QString header) const;
    QString messageHeader(const MessageRecord &) const;
    const MessageRecord *rowMessage(const View &, const Row &) const;
    mutable ChatLayoutCache chatLayouts_;
    const ChatLayout &layoutMessage(const MessageRecord &) const;
    int rowHeight(const Row &) const;
    bool systemMenuVisible() const;
    void syncSystemMenu();
    void update();
    void drawFrame(QPainter &);
    void drawList(QPainter &);
    void drawRoster(QPainter &);
    void drawHeader(QPainter &);
    void drawFooter(QPainter &);
};
} // namespace tmm
#endif
