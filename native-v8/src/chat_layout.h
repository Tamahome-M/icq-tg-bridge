#ifndef TMM_CHAT_LAYOUT_H
#define TMM_CHAT_LAYOUT_H
#include <qstring.h>
#include <qfont.h>
#include <qcolor.h>
#include <stdint.h>
#include <vector>
#include <list>
namespace tmm {
struct ChatText {
    QString header, body;
    bool newLine;
    ChatText() : newLine(false) {}
};
struct ChatRun {
    QString text;
    int x, y, width;
    bool header;
};
struct ChatLayout {
    std::vector<ChatRun> runs;
    int height, lineHeight;
    ChatLayout() : height(0), lineHeight(0) {}
};
// Keep the working set close to one V8 screen. Full text and formatting
// inputs are keys so edits, sender renames and preference changes take effect.
class ChatLayoutCache {
    struct Entry {
        QString formatted, header;
        bool newLine, historical;
        int indent;
        ChatLayout layout;
    };
    std::list<Entry> entries_;
    unsigned characters_;
    QFont font_;
    int width_;
  public:
    ChatLayoutCache() : characters_(0), width_(0) {}
    void clear();
    const ChatLayout &get(const QString &formatted, const QString &header, bool newLine,
                          bool historical, const QFont &font, int width, int indent);
};
QString formatChatHeader(const QString &sender, uint32_t time, bool showSender, bool showTime,
                         bool showDate, int offsetMinutes);
ChatText splitChatText(const QString &formatted, const QString &generatedHeader, bool newLine,
                       bool serverHistory = false);
ChatLayout layoutChatText(const ChatText &, const QFont &, int width, int firstLineIndent = 0);
QColor chatHeaderColor(bool outgoing, const QColor &background);
QColor chatSelectionColor(const QColor &background, const QColor &text);
} // namespace tmm
#endif
