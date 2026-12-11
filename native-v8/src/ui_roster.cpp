#include "window.h"
#include "status_icon.h"
#include <qpainter.h>
#include <qfontmetrics.h>
#include <algorithm>

namespace tmm {
void Window::drawRoster(QPainter &p) {
    View &v = view();
    const int top = 29, area = std::max(1, height() - top - 27);
    const int fontHeight = fontMetrics().height();
    const int line = std::max(17, fontHeight);
    const int visible = std::max(1, area / line);
    const int count = v.rows.size();
    v.top = std::max(0, std::min(v.top, count - visible));
    if (v.selected < v.top)
        v.top = v.selected;
    else if (v.selected >= v.top + visible)
        v.top = v.selected - visible + 1;

    // V3 VirtualTree uses the Black on White scheme, a fixed 16-pixel
    // sprite and no indentation per level (ContactList.setStepSize(0)).
    const int scrollWidth = std::max(4, fontHeight / 3);
    const int right = width() - scrollWidth;
    const int margin = fontHeight / 6 + 1;
    const QFont regular(font());
    QFont bold(regular);
    bold.setBold(true);
    p.save();
    p.setClipRect(0, top, width(), area);
    p.fillRect(0, top, right, area, Qt::white);
    for (int i = v.top, y = top; i < count && y < top + area; ++i, y += line) {
        const Row &r = v.rows[i];
        if (i == v.selected) {
            const int edge = fontHeight > 16 ? 2 : 1;
            p.fillRect(0, y, right, line, QColor(0x60, 0x60, 0xa0));
            p.fillRect(edge, y + edge, right - edge * 2, line - edge * 2,
                       QColor(0xe8, 0xe8, 0xff));
        }
        int x = margin;
        const bool peer = r.rosterIndex >= 0 && size_t(r.rosterIndex) < contacts_.size();
        const ContactRecord *c = peer ? &contacts_[r.rosterIndex] : 0;
        const bool hasChat = peer && chats_.find(r.uin) != chats_.end();
        const QPixmap *atlas = 0;
        unsigned sprite = 0;
        if (c) {
            if (typingPeers_.count(r.uin)) {
                atlas = &messageIcons_;
                sprite = typingMessageIcon;
            } else if (r.value)
                atlas = &messageIcons_;
            else {
                atlas = &statusIcons_;
                sprite = c->noAuth ? 13 : statusIcon(c->status);
            }
        } else if (r.action.compare(0, 13, "group-toggle:") == 0) {
            std::map<std::string, bool>::const_iterator group = collapsed_.find(r.action.substr(13));
            const bool closed = group != collapsed_.end() && group->second;
            const int size = std::max(7, line * 2 / 3);
            const int side = size % 2 ? size : size - 1;
            const int boxY = y + (line - side) / 2;
            p.setPen(QColor(0x80, 0x80, 0x80));
            p.drawRect(x, boxY, side, side);
            p.drawLine(x + 2, boxY + side / 2, x + side - 3, boxY + side / 2);
            if (closed)
                p.drawLine(x + side / 2, boxY + 2, x + side / 2, boxY + side - 3);
            x += std::max(side + 1, fontHeight * 3 / 4);
            if (closed && r.value)
                atlas = &messageIcons_;
        }
        if (atlas && !atlas->isNull()) {
            p.drawPixmap(x, y + (line - 16) / 2, *atlas, sprite * 16, 0, 16, 16);
            x += 17;
        }
        p.setFont(hasChat ? bold : regular);
        p.setPen(c && !c->inRoster ? QColor(0x80, 0x80, 0x80)
                 : hasChat        ? QColor(0, 0, 255)
                                  : QColor(0, 0, 0));
        p.drawText(x + 1, y, std::max(1, right - x - 2), line,
                   Qt::AlignLeft | Qt::AlignVCenter | Qt::SingleLine, r.text);
    }
    p.fillRect(right, top, scrollWidth, area, QColor(0xef, 0xef, 0xef));
    p.setPen(QColor(0xaf, 0xaf, 0xaf));
    p.drawLine(right, top, right, top + area - 1);
    if (count > visible) {
        const int thumb = std::max(7, area * visible / count);
        const int y = top + v.top * (area - thumb) / (count - visible);
        p.fillRect(right, y, scrollWidth, thumb, QColor(0xa8, 0xa8, 0xa8));
        p.fillRect(right + 1, y + 1, scrollWidth - 2, thumb - 2, QColor(0xf0, 0xf0, 0xf0));
    }
    p.restore();
}
} // namespace tmm
