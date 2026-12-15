#include "storage.h"
#include "settings.h"
#include <assert.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <unistd.h>
#include <stdio.h>
#include <fstream>
using namespace tmm;
static void historyOff() {
    char pattern[] = "/tmp/tmm-history-off-XXXXXX";
    const char *root = mkdtemp(pattern);
    assert(root);
    const std::string base(root);
    std::string error;
    Storage first(base);
    MessageRecord message;
    message.uin = 1000001;
    message.outgoing = true;
    message.cookie = 123;
    message.text = "A saved message";
    assert(first.setAccount("one.example", 5190, 12345, error));
    const std::string one = first.accountDir();
    assert(first.appendHistory(message.uin, message, error));
    assert(first.saveDraft(message.uin, "Unsent draft", error));
    assert(first.setAccount("two.example", 5190, 12345, error));
    const std::string two = first.accountDir();
    assert(first.appendHistory(message.uin, message, error));
    assert(atomicWrite(one + "/history-1000001.dat.new-Ab12xZ", "partial", error));
    assert(atomicWrite(one + "/notes.dat", "user data", error));
    assert(atomicWrite(base + "/outside", "outside", error));
    assert(symlink((base + "/outside").c_str(), (one + "/history-2.dat").c_str()) == 0);
    assert(ensureDirectory(base + "/accounts/unknown", error));
    assert(atomicWrite(base + "/accounts/unknown/history-1.dat", "user data", error));
    assert(symlink((base + "/accounts/unknown").c_str(),
                   (base + "/accounts/" + std::string(64, 'f')).c_str()) == 0);
    first.setHistoryLimit(0);
    assert(first.clearAllHistory(error, true));
    assert(access((one + "/history-1000001.dat").c_str(), F_OK) < 0);
    assert(access((two + "/history-1000001.dat").c_str(), F_OK) < 0);
    assert(access((one + "/history-1000001.dat.new-Ab12xZ").c_str(), F_OK) < 0);
    struct stat st;
    assert(lstat((one + "/history-2.dat").c_str(), &st) == 0 && S_ISLNK(st.st_mode));
    std::string text;
    assert(readBounded(base + "/outside", text, 100) && text == "outside");
    assert(readBounded(one + "/notes.dat", text, 100) && text == "user data");
    assert(readBounded(base + "/accounts/unknown/history-1.dat", text, 100));
    Storage restart(base);
    restart.setHistoryLimit(0);
    assert(restart.setAccount("one.example", 5190, 12345, error));
    std::vector<MessageRecord> messages(1, message);
    assert(restart.loadHistory(message.uin, messages) && messages.empty());
    assert(restart.appendHistory(message.uin, message, error));
    messages.push_back(message);
    assert(restart.saveHistory(message.uin, messages, error));
    assert(restart.updateReceipt(message.uin, message.cookie, 2, "read", error));
    assert(access((one + "/history-1000001.dat").c_str(), F_OK) < 0);
    assert(restart.loadDraft(message.uin) == "Unsent draft");
    restart.setHistoryLimit(200);
    assert(restart.loadHistory(message.uin, messages) && messages.empty());
    assert(restart.appendHistory(message.uin, message, error));
    assert(restart.loadHistory(message.uin, messages) && messages.size() == 1);
}
static bool clipCheck(const char *path, bool &truncated) {
    std::string content;
    assert(readBounded(path, content, 100));
    truncated = content == "cut";
    return content == "good" || content == "good second";
}
static void recoverCircles() {
    char pattern[] = "/tmp/tmm-circle-recovery-XXXXXX";
    assert(mkdtemp(pattern));
    Storage store(pattern);
    std::string error;
    assert(store.setAccount("one", 5190, 123456, error));
    const std::string dir = store.accountDir() + "/";
    const std::string clip = store.newCirclePath(1000001);
    const std::string other = store.newCirclePath(1000002);
    const std::string orphan = dir + "capture-12345-1.3gp";
    const std::string empty = dir + "circle-1000001-12345-3.3gp";
    const std::string cut = dir + "circle-1000001-12345-4.3gp.captured";
    const std::string alternate = dir + "circle-1000003-12345-1.3gp";
    const std::string user = dir + "circle-0123-12345-3.3gp";
    const std::string unknown = dir + "circle-123-12345-3.3gp";
    const std::string link = dir + "circle-1000004-12345-4.3gp";
    assert(atomicWrite(clip + ".captured", "good", error));
    assert(atomicWrite(other, "good", error));
    assert(atomicWrite(other + ".captured", "good", error));
    assert(atomicWrite(alternate, "good", error));
    assert(atomicWrite(alternate + ".captured", "good second", error));
    assert(atomicWrite(orphan, "good", error));
    assert(atomicWrite(empty, "", error));
    assert(atomicWrite(cut, "cut", error));
    assert(atomicWrite(user, "cut", error));
    assert(atomicWrite(unknown, "future camera format", error));
    assert(!symlink(user.c_str(), link.c_str()));
    assert(atomicWrite(link + ".captured", "good", error));
    Storage::CircleDrafts drafts;
    assert(store.setAccount("other", 5190, 123456, error));
    store.recoverCircles(drafts, clipCheck);
    assert(drafts.empty() && store.adoptLegacyCircle(orphan, 1000001).empty());
    assert(store.setAccount("one", 5190, 123456, error));
    store.recoverCircles(drafts, clipCheck);
    assert(drafts.size() == 6 && drafts.count(1000003) == 2 && drafts.count(0) == 1);
    assert(drafts.find(1000001)->second == clip && drafts.find(1000002)->second == other);
    assert(access((clip + ".captured").c_str(), F_OK) && access(empty.c_str(), F_OK));
    assert(access((other + ".captured").c_str(), F_OK) && access(cut.c_str(), F_OK));
    struct stat st;
    assert(!lstat(link.c_str(), &st) && S_ISLNK(st.st_mode));
    std::string text;
    assert(readBounded(user, text, 100) && text == "cut");
    assert(readBounded(unknown, text, 100) && text == "future camera format");
    assert(store.adoptLegacyCircle(clip, 1000005).empty());
    assert(!store.adoptLegacyCircle(orphan, 1000005).empty());
    assert(access(orphan.c_str(), F_OK));
    store.recoverCircles(drafts, clipCheck);
    assert(drafts.size() == 6 && !drafts.count(0) && drafts.count(1000005) == 1);
}
int main() {
    recoverCircles();
    historyOff();
    char pattern[] = "/tmp/tmm-storage-XXXXXX";
    char *root = mkdtemp(pattern);
    assert(root);
    std::string base = root, error;
    Settings s;
    assert(s.load(base + "/settings", error));
    s.set("account.0.password", "secret\n\tпароль");
    s.setInt("integer", 42);
    s.setBool("flag", true);
    assert(s.save(error));
    Settings loaded;
    assert(loaded.load(base + "/settings", error));
    assert(loaded.get("account.0.password") == s.get("account.0.password"));
    assert(loaded.getInt("integer") == 42);
    assert(loaded.getBool("flag"));
    assert(atomicWrite(base + "/broken", "TMMN1\n61\t62", error));
    assert(!loaded.load(base + "/broken", error));
    assert(loaded.getInt("integer") == 42);
    assert(!loaded.save(error));
    assert(readBounded(base + "/broken", error, 100) && error == "TMMN1\n61\t62");
    loaded.reset();
    assert(loaded.save(error));
    // An unsuccessful atomic replacement leaves the destination and no .new
    // files. A directory is an unavoidable rename failure even when run as root.
    assert(mkdir((base + "/directory").c_str(), 0700) == 0);
    assert(!atomicWrite(base + "/directory", "data", error));
    struct stat st;
    assert(stat((base + "/directory").c_str(), &st) == 0 && S_ISDIR(st.st_mode));
    assert(symlink((base + "/settings").c_str(), (base + "/link").c_str()) == 0);
    std::string contents;
    assert(!readBounded(base + "/link", contents, 1024));
    Storage a(base);
    a.setHistoryLimit(500);
    assert(a.setAccount("bridge.example", 5190, 123456, error));
    const std::string first = a.accountDir();
    std::vector<MessageRecord> messages;
    assert(a.loadHistory(1000001, messages));
    assert(messages.empty());
    MessageRecord m;
    m.uin = 1000001;
    m.sourceUin = 1000002;
    m.discussionUin = 1000003;
    m.time = 1780000000;
    m.cookie = 0x0102030405060708ULL;
    m.text = "Привет";
    m.nativeId = "tg:123:456";
    m.token = std::string("\0\1\xff", 3);
    m.url = "http://local/audio";
    m.senderName = "Имя";
    m.kind = 4;
    m.music = true;
    m.silent = true;
    m.outgoing = true;
    assert(a.appendHistory(m.uin, m, error));
    m.delivery = 2;
    assert(a.appendHistory(m.uin, m, error));
    assert(a.loadHistory(m.uin, messages));
    assert(messages.size() == 1);
    assert(messages[0].music && messages[0].kind == 4 && messages[0].url == m.url);
    assert(messages[0].delivery == 2 && messages[0].token == m.token &&
           messages[0].cookie == m.cookie && messages[0].discussionUin == m.discussionUin);
    MessageRecord late = m;
    late.delivery = 0;
    late.nativeId.clear();
    assert(a.appendHistory(m.uin, late, error));
    assert(a.loadHistory(m.uin, messages) && messages.size() == 1 && messages[0].delivery == 2 &&
           messages[0].nativeId == m.nativeId);
    a.setHistoryLimit(0);
    std::string beforeDisabled;
    assert(readBounded(first + "/history-1000001.dat", beforeDisabled, 65536));
    assert(a.updateReceipt(m.uin, m.cookie, 1, "max:new-id", error));
    assert(a.appendHistory(m.uin, m, error));
    assert(a.saveHistory(m.uin, messages, error));
    assert(a.loadHistory(m.uin, messages) && messages.empty());
    std::string afterDisabled;
    assert(readBounded(first + "/history-1000001.dat", afterDisabled, 65536) &&
           beforeDisabled == afterDisabled);
    a.setHistoryLimit(500);
    assert(a.loadHistory(m.uin, messages) && messages.size() == 1 &&
           messages[0].nativeId == m.nativeId);
    // One provider message can be split into several OSCAR deliveries, all
    // sharing the same quote locator, even with identical fragment text.
    MessageRecord fragment = messages[0];
    fragment.cookie++;
    assert(a.appendHistory(m.uin, fragment, error));
    assert(a.loadHistory(m.uin, messages) && messages.size() == 2);
    assert(a.appendHistory(m.uin, fragment, error));
    assert(a.loadHistory(m.uin, messages) && messages.size() == 2);
    // A server-history record without a delivery cookie matches only the
    // corresponding content, not every fragment with this provider locator.
    fragment.cookie = 0;
    fragment.text = "Ещё один фрагмент";
    assert(a.appendHistory(m.uin, fragment, error));
    assert(a.loadHistory(m.uin, messages) && messages.size() == 3);
    assert(a.appendHistory(m.uin, fragment, error));
    assert(a.loadHistory(m.uin, messages) && messages.size() == 3);
    assert(a.saveDraft(m.uin, "Черновик", error));
    std::vector<uint32_t> quiet;
    quiet.push_back(m.uin);
    quiet.push_back(m.uin);
    quiet.push_back(0);
    assert(a.saveQuietChats(quiet, error));
    assert(a.quietChats().size() == 1);
    std::vector<std::string> templates;
    templates.push_back("Да\nНет");
    assert(a.saveTemplates(templates, error));
    assert(a.templates() == templates);
    std::vector<ContactRecord> contacts(1);
    contacts[0].uin = m.uin;
    contacts[0].name = "Чат";
    contacts[0].status = 0;
    contacts[0].inRoster = true;
    contacts[0].group = "Telegram";
    assert(a.saveRoster(contacts, error));
    contacts.clear();
    assert(a.loadRoster(contacts));
    assert(contacts.size() == 1 && contacts[0].status == 0xffffffffU && contacts[0].name == "Чат");
    // Same UIN on another bridge/account must never expose existing data.
    assert(a.setAccount("other.example", 5190, 123456, error));
    assert(a.accountDir() != first);
    assert(a.loadDraft(m.uin).empty());
    assert(a.quietChats().empty());
    assert(a.loadHistory(m.uin, messages) && messages.empty());
    assert(a.setAccount("bridge.example", 5190, 654321, error));
    assert(a.loadDraft(m.uin).empty());
    assert(a.setAccount("bridge.example", 5190, 123456, error));
    assert(a.loadDraft(m.uin) == "Черновик");
    messages.assign(600, m);
    for (unsigned i = 0; i < messages.size(); ++i) {
        messages[i].cookie = i + 1;
        messages[i].nativeId = "";
        messages[i].text = std::string(5000, 'x');
    }
    assert(a.saveHistory(m.uin, messages, error));
    assert(a.loadHistory(m.uin, messages, 500));
    assert(!messages.empty() && messages.size() < 500 && messages.back().cookie == 600);
    assert(a.loadHistory(m.uin, messages, 3) && messages.size() == 3 &&
           messages.front().cookie == 598);
    // Truncated local data is not silently destroyed by an incoming message.
    assert(atomicWrite(first + "/history-1000001.dat", "TMH1\0", error));
    assert(!a.appendHistory(m.uin, m, error));
    assert(readBounded(first + "/history-1000001.dat", contents, 100) && contents == "TMH1");
    assert(a.clearAllHistory(error));
    assert(a.loadHistory(m.uin, messages) && messages.empty());
    assert(a.loadDraft(m.uin) == "Черновик");
    assert(a.templates() == templates);
    assert(a.clearHistory(m.uin, error));
    assert(ensureDirectory(first + "/cache", error));
    assert(atomicWrite(first + "/cache/media-Ab12xZ.jpg", "download", error));
    assert(atomicWrite(first + "/cache/media-Q123Az.PDF", "document", error));
    assert(atomicWrite(first + "/cache/media-Q123Az.", "legacy trailing dot", error));
    assert(atomicWrite(first + "/cache/media-Q123Az.longextension1", "unknown", error));
    assert(atomicWrite(first + "/cache/media-Q123Az.mp3.keep", "unknown", error));
    assert(symlink((base + "/outside.dat").c_str(), (first + "/cache/media-Q123Az.zip").c_str()) == 0);
    assert(atomicWrite(first + "/cache/my-photo.jpg", "user file", error));
    assert(atomicWrite(first + "/capture-123.jpg", "unsent photo", error));
    assert(cleanupCachedMedia(base, error));
    assert(access((first + "/cache/media-Ab12xZ.jpg").c_str(), F_OK) < 0);
    assert(access((first + "/cache/media-Q123Az.PDF").c_str(), F_OK) < 0);
    assert(access((first + "/cache/media-Q123Az.").c_str(), F_OK) < 0);
    assert(access((first + "/cache/media-Q123Az.longextension1").c_str(), F_OK) == 0);
    assert(access((first + "/cache/media-Q123Az.mp3.keep").c_str(), F_OK) == 0);
    struct stat cacheLink;
    assert(lstat((first + "/cache/media-Q123Az.zip").c_str(), &cacheLink) == 0 && S_ISLNK(cacheLink.st_mode));
    assert(access((first + "/cache/my-photo.jpg").c_str(), F_OK) == 0);
    assert(access((first + "/capture-123.jpg").c_str(), F_OK) == 0);
    // Reset spans every managed account, but never a user file or link target.
    assert(atomicWrite(first + "/cache/media-Ab12xZ.3gp", "download", error));
    assert(atomicWrite(first + "/cache/media-not-random.jpg", "unknown", error));
    assert(atomicWrite(first + "/capture-123-1.jpg", "owned capture", error));
    assert(atomicWrite(first + "/notes.txt", "user note", error));
    assert(atomicWrite(first + "/history-1000001.dat.new-Ab12xZ", "interrupted save", error));
    assert(atomicWrite(base + "/outside.dat", "external target", error));
    assert(unlink((first + "/roster.dat").c_str()) == 0);
    assert(symlink((base + "/outside.dat").c_str(), (first + "/roster.dat").c_str()) == 0);
    assert(a.setAccount("other.example", 5190, 123456, error));
    const std::string second = a.accountDir();
    assert(a.saveDraft(m.uin, "Another draft", error));
    assert(a.saveTemplates(templates, error));
    assert(a.appendHistory(m.uin, m, error));
    assert(ensureDirectory(base + "/accounts/not-an-account", error));
    assert(atomicWrite(base + "/accounts/not-an-account/history-1.dat", "user file", error));
    const std::string linked = base + "/accounts/" + std::string(64, 'f');
    assert(symlink((base + "/accounts/not-an-account").c_str(), linked.c_str()) == 0);
    assert(a.resetAll(error));
    assert(access((first + "/draft-1000001.dat").c_str(), F_OK) < 0);
    assert(access((first + "/templates.dat").c_str(), F_OK) < 0);
    assert(access((first + "/quiet.dat").c_str(), F_OK) < 0);
    assert(access((first + "/capture-123-1.jpg").c_str(), F_OK) < 0);
    assert(access((first + "/history-1000001.dat.new-Ab12xZ").c_str(), F_OK) < 0);
    assert(access((first + "/cache/media-Ab12xZ.3gp").c_str(), F_OK) < 0);
    assert(access((second + "/history-1000001.dat").c_str(), F_OK) < 0);
    assert(access((second + "/draft-1000001.dat").c_str(), F_OK) < 0);
    assert(access((second + "/templates.dat").c_str(), F_OK) < 0);
    assert(access((first + "/cache/my-photo.jpg").c_str(), F_OK) == 0);
    assert(access((first + "/cache/media-not-random.jpg").c_str(), F_OK) == 0);
    assert(access((first + "/capture-123.jpg").c_str(), F_OK) == 0);
    assert(access((first + "/notes.txt").c_str(), F_OK) == 0);
    assert(readBounded(base + "/outside.dat", contents, 100) && contents == "external target");
    assert(lstat((first + "/roster.dat").c_str(), &st) == 0 && S_ISLNK(st.st_mode));
    assert(lstat(linked.c_str(), &st) == 0 && S_ISLNK(st.st_mode));
    assert(readBounded(base + "/accounts/not-an-account/history-1.dat", contents, 100) &&
           contents == "user file");
    // A redirected accounts root must fail instead of traversing its target.
    assert(ensureDirectory(base + "/redirected", error));
    assert(symlink((base + "/accounts").c_str(), (base + "/redirected/accounts").c_str()) == 0);
    Storage redirected(base + "/redirected");
    assert(!redirected.resetAll(error) && !error.empty());
    assert(access((base + "/accounts/not-an-account/history-1.dat").c_str(), F_OK) == 0);
    printf("storage/settings and constrained all-account reset OK (%s)\n", root);
    return 0;
}
