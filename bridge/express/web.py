"""Клиент пользовательского аккаунта eXpress.

Официального API для обычного аккаунта у eXpress нет, а переписка
шифруется на стороне клиента. Поэтому здесь работает сам веб-клиент
corp.express в Chromium без окна: он входит, получает ключи и
расшифровывает сообщения, а мы читаем уже готовое из его состояния
(redux-хранилище страницы) и отправляем через его же поле ввода.

Страница одна, и открыт в ней один чат, поэтому все действия идут по
очереди под замком. Открытый чат веб-клиент считает прочитанным, так что
после истории и отправки возвращаемся к списку: иначе всё входящее в этот
чат помечалось бы прочитанным само.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import re
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import async_playwright

from .browser import is_logged_in, open_app, open_context, prepare
from ..quotes import check_size

log = logging.getLogger("express")

READY_TIMEOUT = 60          # сколько ждать связи с сервером после запуска
CHAT_TIMEOUT = 20           # сколько ждать, пока откроется чат
DOWNLOAD_TIMEOUT = 60       # сколько ждать, пока страница скачает и расшифрует файл
UPLOAD_TIMEOUT = 180        # сколько ждать загрузки файла на сервер
TYPING_PULSE = 3            # как часто «нажимать клавишу», чтобы «печатает» не гасло
TYPING_MAX = 40             # дольше не держим: телефон мог не сообщить, что перестал
SEND_TIMEOUT = 20           # сколько ждать появления отправленного сообщения
WATCHDOG_SECONDS = 30
MESSAGE_INPUT = ".slate-message-input"
# Что веб-клиент принимает как картинку; остальное уходит документом.
IMAGE_MIMES = {"image/gif", "image/jpeg", "image/png", "image/webp", "image/bmp", "image/vnd.microsoft.icon"}
PENDING_ATTACHMENT = ".attachment-dialog, .input-attachment__file"
# Упоминание в тексте — заглушка с номером, а кто упомянут, лежит рядом в
# payload.mentions: @ — человек или «все», @@ — контакт, ## — чат, канал, тема.
MENTION = re.compile(r"(##|@{1,2})\{mention:([0-9a-fA-F-]{36})\}")
QUOTE_CHARS = 60            # сколько символов цитаты показывать в ответе
MENU_READ = "Отметить как прочитанное"
MENU_MUTE = "Выключить уведомления"
MENU_UNMUTE = "Включить уведомления"
MODAL_DISMISS = "Больше не показывать"

# Same action as the native forwarding dialog. Use the full objects from
# the store: the slim message omits attachment handles and policy metadata.
JS_FORWARD = """([sourceId, messageId, targetId]) => {
  const store = window.__store, state = store.getState();
  const message = state.messages.find(m => m.syncId === messageId && m.groupChatId === sourceId);
  const sourceChat = state.chats.find(c => c.groupChatId === sourceId);
  const target = state.chats.find(c => c.groupChatId === targetId);
  if (!message || message.deletedAt || !sourceChat || !target) return false;
  store.dispatch({type: 'FORWARD_MESSAGES', payload: {messages: [message], sourceChat,
    forwardDestinations: [{id: targetId, chatId: targetId, name: target.name,
      type: target.chatType, connType: target.connType}]}});
  return true;
}"""

# Находит redux-хранилище приложения через корень React и кладёт в window.
JS_STORE = """() => {
  if (window.__store) return true;
  const root = document.querySelector('#app');
  if (!root) return false;
  const key = Object.keys(root).find(k => k.startsWith('__reactContainer') || k.startsWith('_reactRootContainer'));
  let fiber = root[key];
  if (fiber && fiber._internalRoot) fiber = fiber._internalRoot.current;
  const seen = new Set(), stack = [fiber];
  let n = 0;
  while (stack.length && n < 20000) {
    const f = stack.pop();
    if (!f || seen.has(f)) continue;
    seen.add(f); n++;
    const p = f.memoizedProps;
    const store = p && (p.store || (p.value && p.value.store));
    if (store && store.getState) { window.__store = store; return true; }
    stack.push(f.sibling, f.child);
  }
  return false;
}"""

# Веб-клиент расшифровывает файл и отдаёт его странице как Blob. Запоминаем
# последние такие объекты, чтобы забрать уже расшифрованное содержимое.
JS_BLOBS = """(() => {
  if (window.__exBlobs) return;
  window.__exBlobs = [];
  window.__exBlobSeq = 0;
  window.__exKeepBlob = function (entry) {
    window.__exBlobs.push(entry);
    let bytes = window.__exBlobs.reduce((n, b) => n + b.size, 0);
    // A single large file may be in use; do not retain thirty such files.
    while (window.__exBlobs.length > 1 &&
           (window.__exBlobs.length > 30 || bytes > 32 * 1024 * 1024)) {
      bytes -= window.__exBlobs.shift().size;
    }
  };
  const create = URL.createObjectURL;
  const revoke = URL.revokeObjectURL;
  URL.revokeObjectURL = function (url) {
    window.__exBlobs = window.__exBlobs.filter(b => b.url !== url);
    return revoke.call(URL, url);
  };
  URL.createObjectURL = function (b) {
    const url = create.call(URL, b);
    if (b instanceof Blob && b.size) {
      window.__exKeepBlob({seq: ++window.__exBlobSeq, url, blob: b, size: b.size, type: b.type});
    }
    return url;
  };
})()"""

JS_BLOB_BYTES = """async (seq) => {
  const entry = window.__exBlobs.find(b => b.seq === seq);
  const bytes = new Uint8Array(await entry.blob.arrayBuffer());
  let text = '';
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(text);
}"""

JS_MESSAGE_BLOB = """async ([size, after, id]) => {
  const m = window.__store.getState().messages.find(m => m.syncId === id);
  const p = m && m.payload && m.payload.payload;
  const url = p && p.fileBlob;
  if (typeof url !== 'string' || !url.startsWith('blob:')) return 0;
  let b = window.__exBlobs.find(b => b.url === url);
  if (!b) {
    // The native client may still hold the URL after our small cache evicts
    // it. Read that exact local Blob; never substitute an equal-sized file.
    try {
      const blob = await (await fetch(url)).blob();
      if (blob.size !== size) return 0;
      b = {seq: ++window.__exBlobSeq, url, blob, size: blob.size, type: blob.type};
      if (window.__exKeepBlob) window.__exKeepBlob(b);
      else window.__exBlobs.push(b);
    } catch (_) { return 0; }
  }
  return b.size === size && b.seq > after ? b.seq : 0;
}"""

# Общие помощники страницы: событие без тяжёлых и секретных полей, имя по huid.
JS_HELPERS = """() => {
  window.__exSlim = (e) => {
    if (!e) return null;
    const p = Object.assign({}, e.payload || {});
    delete p.bodyAstTree;
    if (p.forward && p.forward.senderHuid) p.forward = Object.assign({senderName: window.__exName(p.forward.senderHuid)}, p.forward);
    if (p.reply) {
      // Цитата несёт копию исходного сообщения; автора подписываем именем.
      const src = Object.assign({}, p.reply.payload || {});
      delete src.bodyAstTree;
      p.reply = Object.assign({}, p.reply, {payload: src, senderHuid: src.from || '', senderName: src.from ? window.__exName(src.from) : ''});
    }
    return {syncId: e.syncId, groupChatId: e.groupChatId, eventType: e.eventType, sender: e.sender,
            insertedAt: e.insertedAt, editedAt: e.editedAt, deletedAt: e.deletedAt, payload: p,
            decryptionStatus: e.decryptionStatus,
            // Под сообщением начато обсуждение; счётчик ответов страница держит
            // отдельно и не всегда.
            threadStarted: !!(e.meta && e.meta.threadStarted), threadCount: e.threadMessagesCounter || 0};
  };
  window.__exName = (huid) => {
    const p = window.__store.getState().profiles[huid];
    if (!p) return '';
    const pick = (x) => (x && x.name) || '';
    return pick(p.phonebookProfile) || pick(p.ctsProfile) || pick(p.rtsProfile);
  };
  window.__exPhones = (profile) => {
    if (!profile) return [];
    const saved = profile.phonebookProfile, work = profile.ctsProfile;
    // The stock contact card displays the saved contact and the comma-separated
    // office phone/otherPhone fields. SIP addresses belong to the eXpress dialer.
    return [saved && saved.contactType === 'phone' && saved.contact,
            work && work.phone, work && work.otherPhone]
      .filter(value => typeof value === 'string' || typeof value === 'number')
      .flatMap(value => String(value).split(',').map(number => number.trim()))
      .filter(number => /^[+0-9(][0-9 ().-]*$/.test(number));
  };
  window.__exAvatar = (huid) => {
    const p = window.__store.getState().profiles[huid];
    if (!p) return '';
    const pick = (x) => (x && (x.avatar || x.avatarPreview)) || '';
    return pick(p.ctsProfile) || pick(p.rtsProfile);
  };
  window.__exPresence = (huid) => {
    const p = window.__store.getState().presences.userPresences.get(huid);
    return p ? {status: p.status, changed: p.statusChanged || 0} : null;
  };
  window.__exChat = (c) => ({
    id: c.groupChatId, type: c.chatType, name: c.name || (c.opponent ? window.__exName(c.opponent.userHuid) : ''),
    phones: c.chatType === 'chat' && c.opponent ?
      window.__exPhones(window.__store.getState().profiles[c.opponent.userHuid]) : [],
    opponent: c.opponent ? c.opponent.userHuid : null, unread: c.unreadCounter || 0,
    muted: !!(c.chatSettings && c.chatSettings.dnd), pinned: !!(c.chatSettings && c.chatSettings.pinned), members: (c.members || []).map(m => m.userHuid),
    presence: c.opponent ? window.__exPresence(c.opponent.userHuid) : null,
    avatar: c.avatar || c.avatarPreview || (c.opponent ? window.__exAvatar(c.opponent.userHuid) : '') || '',
    readAt: c.readPositionAt || 0,
    inboxReadAt: window.__exInboxReads ? (window.__exInboxReads.get(c.groupChatId) || 0)
                                     : (c.positionEventInsertedAt || 0),
    // Обсуждение (тред) — чат с родителем; его номер равен номеру сообщения,
    // под которым оно начато, а само сообщение лежит в starterMessage.
    parent: c.parentChatId || null,
    starter: (c.starterMessage && c.starterMessage.payload && c.starterMessage.payload.body) || '',
    starterSender: (c.starterMessage && c.starterMessage.sender && window.__exName(c.starterMessage.sender)) || '',
    left: !!c.left, membersCount: c.membersCount || (c.members || []).length, updatedAt: c.lastEventInsertedAt || c.updatedAt, last: window.__exSlim(c.lastEvent),
  });
}"""

# Следит за последним событием каждого чата: оно меняется при новом,
# изменённом и удалённом сообщении, даже если чат не открыт.
JS_PHONEBOOK = """self => {
    const s = window.__store.getState(), rows = [], peers = new Map();
    const visible = new Set(s.indexes.visibleChats);
    for (const c of s.chats)
        if (visible.has(c.groupChatId) && !c.left && c.chatType === 'chat' && c.opponent)
            peers.set(c.opponent.userHuid, c.name);
    for (const [huid, profile] of Object.entries(s.profiles)) {
        if (huid === self || !profile || (!profile.phonebookProfile && !peers.has(huid)))
            continue;
        for (const number of window.__exPhones(profile))
            rows.push([peers.get(huid) || window.__exName(huid), number]);
    }
    return rows;
}"""


JS_WATCH = """() => {
  if (window.__exWatching) return;
  window.__exWatching = true;
  const store = window.__store;
  const key = (e) => e ? [e.syncId, e.editedAt || '', e.deletedAt || ''].join('|') : '';
  const last = new Map(), read = new Map(), inbox = new Map();
  // Own read position is separate from readPositionAt (other participants).
  // Keep the last external position for snapshots, too: opening a chat for
  // bridge history/media itself reads it in the web client.
  window.__exInboxReads = new Map();
  let prev = store.getState().chats, messages = store.getState().messages;
  const versions = rows => new Map((rows || []).map(e => [e.syncId, key(e)]));
  let seenMessages = versions(messages);
  // Список чатов может досинхронизироваться уже после нас: событие старее
  // самого свежего из известных на старте — это история, а не новость.
  let floor = 0;
  for (const c of prev) {
    last.set(c.groupChatId, key(c.lastEvent)); read.set(c.groupChatId, c.readPositionAt || 0);
    inbox.set(c.groupChatId, c.positionEventInsertedAt || 0);
    window.__exInboxReads.set(c.groupChatId, c.positionEventInsertedAt || 0);
    floor = Math.max(floor, (c.lastEvent && c.lastEvent.insertedAt) || 0);
  }
  store.subscribe(() => {
    const state = store.getState(), chats = state.chats;
    // The modified item may no longer be the last event of an open chat.
    // Ignore initial loads and history pages that were already edited.
    let emitted;
    if (state.messages !== messages) {
      messages = state.messages;
      const next = versions(messages);
      for (const m of messages || []) {
        if ((m.editedAt || m.deletedAt) && seenMessages.has(m.syncId) && seenMessages.get(m.syncId) !== next.get(m.syncId)) {
          if (!emitted) emitted = new Set();
          emitted.add(next.get(m.syncId));
          window.__expressEmit(JSON.stringify(window.__exSlim(m)));
        }
      }
      seenMessages = next;
    }
    if (chats === prev) return;
    prev = chats;
    for (const c of chats) {
      // До какого времени чат прочитан собеседниками.
      const at = c.readPositionAt || 0;
      if (at > (read.get(c.groupChatId) || 0)) {
        if (read.has(c.groupChatId)) window.__expressEmit(JSON.stringify({watch: 'read', chat: c.groupChatId, at}));
        read.set(c.groupChatId, at);
      }
      const ownAt = c.positionEventInsertedAt || 0;
      if (ownAt > (inbox.get(c.groupChatId) || 0)) {
        inbox.set(c.groupChatId, ownAt);
        // The bridge's own open chat must not cancel its offline delivery.
        if (location.hash !== '#/chats/' + c.groupChatId) {
          window.__exInboxReads.set(c.groupChatId, ownAt);
          window.__expressEmit(JSON.stringify({watch: 'inbox-read', chat: c.groupChatId, at: ownAt}));
        }
      }
      const k = key(c.lastEvent);
      if (last.get(c.groupChatId) === k) continue;
      const e = c.lastEvent, before = last.get(c.groupChatId);
      last.set(c.groupChatId, k);
      if (e && !(emitted && emitted.has(k)) && ((e.insertedAt || 0) > floor ||
                ((e.editedAt || e.deletedAt) && before && before.startsWith(e.syncId + '|'))))
        window.__expressEmit(JSON.stringify(window.__exSlim(e)));
    }
  });
  // «Печатает»: Map чат -> Map человек -> чем занят. Себя не считаем.
  const typingNow = () => {
    const me = store.getState().user.huid, out = new Set();
    for (const [chat, who] of store.getState().typing)
      for (const huid of who.keys()) if (huid !== me) out.add(chat);
    return out;
  };
  let typingMap = store.getState().typing, typing = typingNow();
  store.subscribe(() => {
    if (store.getState().typing === typingMap) return;
    typingMap = store.getState().typing;
    const now = typingNow();
    for (const chat of now) if (!typing.has(chat)) window.__expressEmit(JSON.stringify({watch: 'typing', chat, active: true}));
    for (const chat of typing) if (!now.has(chat)) window.__expressEmit(JSON.stringify({watch: 'typing', chat, active: false}));
    typing = now;
  });
  // Входящий вызов: страница переходит в состояние «offer», а в каком он
  // чате, знает запись о звонке с тем же номером.
  let ringing = null;
  store.subscribe(() => {
    const st = store.getState(), g = st.groupCall;
    if (!(g.isIncomingCall && g.status === 'offer' && g.callId)) { if (g.status === 'idle') ringing = null; return; }
    if (ringing === g.callId) return;
    ringing = g.callId;
    const call = st.voexCalls.find(v => (v.callId || v.id) === g.callId) || {};
    const chat = call.groupChatId || call.chatId || g.parentGroupChatId;
    if (chat) window.__expressEmit(JSON.stringify({watch: 'call', chat, sender: g.callOfferSender || '', callId: g.callId}));
  });
  // Присутствие: Map человек -> {status, statusChanged}.
  const seen = new Map();
  let presences = null;
  const presence = () => {
    const map = store.getState().presences.userPresences;
    if (map === presences) return;
    presences = map;
    for (const [huid, p] of map) {
      const k = p.status + '|' + p.statusChanged;
      if (seen.get(huid) === k) continue;
      seen.set(huid, k);
      window.__expressEmit(JSON.stringify({watch: 'presence', huid, status: p.status, changed: p.statusChanged || 0}));
    }
  };
  presence();
  store.subscribe(presence);
}"""

# Помечает строку чата в списке слева, чтобы по ней можно было щёлкнуть:
# номер чата лежит только в свойствах React-компонента строки.
JS_TAG_ENTRY = """(id) => {
  for (const el of document.querySelectorAll('.chat-list-entry')) {
    const key = Object.keys(el).find(k => k.startsWith('__reactFiber') || k.startsWith('__reactInternalInstance'));
    let fiber = el[key];
    for (let i = 0; i < 12 && fiber; i++, fiber = fiber.return) {
      const chat = (fiber.memoizedProps || {}).chat;
      if (chat && chat.groupChatId) {
        if (chat.groupChatId === id) { el.setAttribute('data-ex-chat', id); return true; }
        break;
      }
    }
  }
  return false;
}"""

# Картинка аватарки из строки чата: страница уже загрузила её со своими
# правами, забираем те же байты.
JS_AVATAR = """async (id) => {
  const img = document.querySelector('[data-ex-chat="' + id + '"] .chat-avatar img');
  if (!img || !img.src) return null;
  const response = await fetch(img.src, {credentials: 'include'});
  if (!response.ok) return null;
  const bytes = new Uint8Array(await response.arrayBuffer());
  let text = '';
  for (let i = 0; i < bytes.length; i += 0x8000) text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  return btoa(text);
}"""

JS_STATUS = """() => {
  const s = window.__store.getState();
  return {alive: !!s.ui.isConnectionAlive, huid: s.user.huid, name: s.user.name, path: s.router.location.pathname};
}"""


@dataclass
class Attachment:
    kind: str                   # image, voice, file, video, sticker, ...
    name: str
    size: int
    mime: str
    duration: int = 0           # секунды, для голосовых и видео
    width: int = 0              # размеры уменьшенной копии
    height: int = 0
    url: str = ""               # открытая ссылка (только стикеры)


@dataclass
class Message:
    chat_id: str
    id: str                     # syncId события на сервере
    sender: str                 # huid отправителя
    sender_name: str
    text: str
    kind: str                   # payload.type: text, image, file, ...
    event: str                  # eventType: message_new, added_to_chat, ...
    ts: float                   # секунды Unix
    outgoing: bool
    edited: bool = False
    deleted: bool = False
    mentions_me: bool = False   # упомянули меня лично или всех участников
    mentions: list[str] = field(default_factory=list)   # huid упомянутых людей
    attachment: Attachment | None = None
    call: str = ""              # incoming — мне звонят, missed — пропущенный; иначе пусто
    thread_started: bool = False   # под этим сообщением есть обсуждение
    thread_count: int = 0       # сколько в нём ответов, если страница знает
    sent_mark: int = 0          # время сообщения в мс, как его держит страница (для on_read)
    raw: dict = field(default_factory=dict, repr=False)


@dataclass
class Chat:
    id: str
    type: str                   # chat (личный), group_chat, channel, ...
    title: str
    opponent: str | None        # huid собеседника в личном чате
    unread: int
    muted: bool
    pinned: bool
    members: list[str]
    left: bool
    parent: str | None = None   # у обсуждения (type == "thread") — чат, в котором оно начато
    starter: str = ""           # текст сообщения, под которым начато обсуждение
    starter_sender: str = ""    # и кто его написал
    avatar: str = ""            # ссылка на аватарку как её знает страница; пусто — нет
    read_at: int = 0            # до какого времени (мс) чат прочитан собеседниками
    inbox_read_at: int = 0      # own read position, excluding bridge UI reads this session
    status: str = ""            # online / offline собеседника личного чата; пусто — неизвестно
    status_changed: float = 0   # когда статус сменился, секунды Unix
    members_count: int = 0
    updated: float = 0
    last: Message | None = None
    phones: tuple[str, ...] = ()


class NotLoggedIn(RuntimeError):
    pass


class ExpressClient:
    def __init__(self, profile_dir: str = "session",
                 on_message: Callable[[Message], Awaitable[None]] | None = None,
                 headless: bool = True,
                 on_typing: Callable[[str, bool], Awaitable[None]] | None = None,
                 on_presence: Callable[[str, str, float], Awaitable[None]] | None = None,
                 on_read: Callable[[str, int], Awaitable[None]] | None = None,
                 executable: str = "", devtools_port: int = 0,
                 trust_ca: list[str] | None = None,
                 on_inbox_read: Callable[[str, int], Awaitable[None]] | None = None):
        self.profile_dir = profile_dir
        self.trust_ca = list(trust_ca or [])  # сертификаты УЦ, которым верить сверх встроенных
        self.executable = executable        # системный Chromium; пусто — скачанный Playwright
        self.devtools_port = devtools_port  # отладочный порт Chrome на localhost; 0 — закрыт
        self.on_message = on_message
        self.on_typing = on_typing          # (чат, печатают ли)
        self.on_presence = on_presence      # (huid, online/offline, когда сменился)
        # (чат, время в мс): собеседники прочитали всё до этого времени. Счёт
        # тот же, что у Message.sent_mark отправленного сообщения.
        self.on_read = on_read
        self.on_inbox_read = on_inbox_read
        self.headless = headless
        self.huid = ""
        self.name = ""
        self._pw = None
        self._ctx = None
        self._page = None
        self._lock = asyncio.Lock()
        self._watchdog: asyncio.Task | None = None
        self._typing: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False

    # --- запуск и остановка ---

    async def start(self) -> None:
        self._stopping = False
        try:
            await self._launch()
        except (asyncio.CancelledError, Exception):
            await self.stop()
            raise
        self._watchdog = asyncio.create_task(self._watch(), name="express-watchdog")

    async def wait_disconnected(self) -> None:
        if self._watchdog is not None:
            await self._watchdog

    async def _launch(self) -> None:
        prepare()
        self._pw = await async_playwright().start()
        self._ctx = await open_context(self._pw, self.profile_dir, self.headless, self.executable,
                                       self.devtools_port, self.trust_ca)
        await self._ctx.expose_binding("__expressEmit", self._on_emit)
        await self._ctx.add_init_script(JS_BLOBS)
        # Содержимое забираем из памяти страницы, сохранение на диск не нужно.
        self._ctx.on("page", lambda page: page.on("download", self._drop_download))
        for page in self._ctx.pages:
            page.on("download", self._drop_download)
        await self._load()

    async def _shutdown(self) -> None:
        for closing in (self._ctx and self._ctx.close, self._pw and self._pw.stop):
            if closing:
                try:
                    await asyncio.wait_for(closing(), 15)
                except Exception:
                    log.debug("eXpress: браузер закрылся с ошибкой", exc_info=True)
        self._ctx = self._pw = self._page = None

    async def stop(self) -> None:
        self._stopping = True
        tasks = set(self._tasks)
        if self._typing is not None:
            tasks.add(self._typing)
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is not None:
            tasks.add(watchdog)
        tasks.discard(asyncio.current_task())
        self._stop_typing()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self._shutdown()

    def _drop_download(self, download) -> None:
        if self._stopping:
            return
        task = asyncio.create_task(download.cancel())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _load(self) -> None:
        page = self._page = await open_app(self._ctx)
        if not await is_logged_in(page):
            raise NotLoggedIn(f"в профиле {self.profile_dir} python3 run.py login express")
        await page.wait_for_function(JS_STORE, timeout=READY_TIMEOUT * 1000)
        await page.evaluate(JS_HELPERS)
        try:
            await page.wait_for_function("() => window.__store.getState().ui.isConnectionAlive",
                                         timeout=READY_TIMEOUT * 1000)
        except PlaywrightError:
            raise ConnectionError("нет связи с сервером eXpress") from None
        # Список чатов досинхронизируется после соединения: дать ему улечься,
        # чтобы старые последние сообщения не пришли как новые.
        await page.wait_for_timeout(3000)
        dismiss = page.get_by_text(MODAL_DISMISS)
        if await dismiss.count():
            await dismiss.first.click()
        status = await page.evaluate(JS_STATUS)
        self.huid, self.name = status["huid"], status["name"]
        await page.evaluate(JS_WATCH)
        log.info("eXpress: вошли как %s (%s)", self.name, self.huid)

    async def _watch(self) -> None:
        """Перевесить слежение после перезагрузки; сбой отдаём циклу моста."""
        while True:
            await asyncio.sleep(WATCHDOG_SECONDS)
            async with self._lock:
                if not await self._page.evaluate("() => !!window.__exWatching"):
                    log.warning("страница eXpress перезагрузилась, подключаюсь заново")
                    await self._load()
                if not await self.connected():
                    raise ConnectionError("нет связи с сервером eXpress")

    # --- события ---

    def _message(self, raw: dict, names: dict[str, str] | None = None) -> Message:
        payload = raw.get("payload") or {}
        sender = raw.get("sender") or payload.get("from") or ""
        text = payload.get("body") or ""
        found = {m.get("mentionId"): m for m in payload.get("mentions") or [] if isinstance(m, dict)}
        mentions: list[str] = []
        mentions_me = False

        def named(match: re.Match) -> str:
            nonlocal mentions_me
            mention = found.get(match.group(2)) or {}
            data = mention.get("mentionData") or {}
            kind = mention.get("mentionType") or ""
            huid = data.get("userHuid") or ""
            if huid:
                mentions.append(huid)
            if kind == "all" or (huid and huid == self.huid):
                mentions_me = True
            name = data.get("name") or ("все" if kind == "all" else "?")
            return ("#" if match.group(1) == "##" else "@") + name

        text = MENTION.sub(named, text)
        forward = payload.get("forward") or {}
        if forward:
            origin = forward.get("senderName") or ""
            source = forward.get("sourceName") or ""
            if source and source != origin:
                origin = f"{origin} из «{source}»" if origin else f"«{source}»"
            text = f"[переслано от {origin}] {text}" if origin else f"[переслано] {text}"
        reply = payload.get("reply") or {}
        # Native eXpress uses quote=true as a flag; the original text lives
        # in reply.payload.body. Retain compatibility with textual quotes.
        quote = reply.get("quote")
        if not isinstance(quote, str) or not quote:
            quote = (reply.get("payload") or {}).get("body")
        quoted = " ".join(quote.split()) if isinstance(quote, str) else ""
        if not quoted and (reply.get("senderHuid") or reply.get("syncId")
                           or (reply.get("payload") or {}).get("type")):
            quoted = "сообщение"
        if quoted:
            if len(quoted) > QUOTE_CHARS:
                quoted = quoted[:QUOTE_CHARS].rstrip() + "…"
            who = "мне" if reply.get("senderHuid") == self.huid else reply.get("senderName") or ""
            text = f"[в ответ {who}: {quoted}] {text}" if who else f"[в ответ на: {quoted}] {text}"
        attachment = None
        file = payload.get("payload") or {}
        sticker = payload.get("sticker") or {}
        if file.get("file"):
            attachment = Attachment(
                kind=payload.get("type") or "file", name=file.get("fileName") or "",
                size=file.get("fileSize") or 0, mime=file.get("fileMimeType") or "",
                duration=file.get("duration") or 0, width=file.get("filePreviewWidth") or 0,
                height=file.get("filePreviewHeight") or 0)
        elif sticker.get("link"):
            attachment = Attachment(kind="sticker", name="sticker.png", size=0, mime="image/png",
                                    url=sticker["link"])
        # Звонок — не сообщение, а событие чата: начало (мне звонят) и конец
        # (со списком тех, кто не ответил).
        call = ""
        event = raw.get("eventType") or ""
        if event == "call_start" and sender != self.huid:
            call, text = "incoming", "[входящий звонок]"
        elif event == "call_end" and self.huid in (payload.get("missedHuids") or []):
            call, text = "missed", "[пропущенный звонок]"
        return Message(
            chat_id=raw.get("groupChatId") or payload.get("groupChatId") or "",
            id=raw.get("syncId") or "",
            sender=sender,
            sender_name=(names or {}).get(sender, ""),
            text=text,
            kind=payload.get("type") or "",
            event=raw.get("eventType") or "",
            ts=(raw.get("insertedAt") or 0) / 1000,
            outgoing=sender == self.huid,
            edited=bool(raw.get("editedAt")),
            deleted=bool(raw.get("deletedAt")),
            mentions_me=mentions_me,
            mentions=mentions,
            attachment=attachment,
            call=call,
            thread_started=bool(raw.get("threadStarted")),
            thread_count=int(raw.get("threadCount") or 0),
            sent_mark=int(raw.get("insertedAt") or 0),
            raw=raw,
        )

    def _on_emit(self, _source, data: str) -> None:
        if self._stopping:
            return
        raw = json.loads(data)
        watch = raw.get("watch")
        if watch == "typing":
            job = self.on_typing and self.on_typing(raw["chat"], bool(raw["active"]))
        elif watch == "call":
            # Вызов оформляем как событие чата — тем же видом, что остальные.
            job = self.on_message and self._deliver({
                "syncId": raw["callId"], "groupChatId": raw["chat"], "eventType": "call_start",
                "sender": raw.get("sender") or "", "insertedAt": int(time.time() * 1000), "payload": {}})
        elif watch == "read":
            job = self.on_read and self.on_read(raw["chat"], int(raw["at"]))
        elif watch == "inbox-read":
            job = self.on_inbox_read and self.on_inbox_read(raw["chat"], int(raw["at"]))
        elif watch == "presence":
            job = self.on_presence and self.on_presence(raw["huid"], raw.get("status") or "",
                                                        (raw.get("changed") or 0) / 1000)
        else:
            job = self.on_message and self._deliver(raw)
        if not job:
            return
        task = asyncio.create_task(self._guard(job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guard(self, job) -> None:
        try:
            await job
        except Exception:
            log.exception("обработчик события eXpress упал")

    async def _deliver(self, raw: dict) -> None:
        name = await self._page.evaluate("(h) => window.__exName(h)", raw.get("sender") or "")
        await self.on_message(self._message(raw, {raw.get("sender") or "": name}))

    # --- чтение ---

    async def connected(self) -> bool:
        return bool((await self._page.evaluate(JS_STATUS))["alive"])

    async def phonebook(self):
        return await self._page.evaluate(JS_PHONEBOOK, self.huid)

    async def chats(self) -> list[Chat]:
        rows = await self._page.evaluate(
            """() => { const s = window.__store.getState(), shown = new Set(s.indexes.visibleChats);
                 // Только то, что стоит в списке чатов: под каждый звонок eXpress
                 // заводит служебный чат (voex_call), в список он не попадает.
                 return s.chats.filter(c => shown.has(c.groupChatId) && c.chatType !== 'voex_call')
                               .map(window.__exChat); }""")
        result = []
        for row in rows:
            last = self._message(row["last"]) if row["last"] else None
            result.append(Chat(id=row["id"], type=row["type"], title=row["name"], opponent=row["opponent"],
                               unread=row["unread"], muted=row["muted"], pinned=row["pinned"],
                               members=row["members"],
                               left=row["left"], parent=row["parent"], starter=row["starter"],
                               starter_sender=row["starterSender"],
                               phones=tuple(row["phones"]), avatar=row["avatar"], read_at=int(row["readAt"]),
                               inbox_read_at=int(row.get("inboxReadAt") or 0),
                               status=(row["presence"] or {}).get("status") or "",
                               status_changed=((row["presence"] or {}).get("changed") or 0) / 1000,
                               members_count=row["membersCount"], updated=(row["updatedAt"] or 0) / 1000, last=last))
        result.sort(key=lambda c: c.updated, reverse=True)
        return result

    async def user_name(self, huid: str) -> str:
        return await self._page.evaluate("(h) => window.__exName(h)", huid)

    async def _open(self, chat_id: str) -> None:
        page = self._page
        await page.evaluate("(id) => { location.hash = '#/chats/' + id }", chat_id)
        await page.wait_for_function(
            """(id) => { const s = window.__store.getState(); const ui = s.ui.chats[id];
                 return s.router.location.pathname.endsWith(id) && ui && ui.state === 'idle'
                        && !ui.loaderTop && !ui.loaderMiddle && !ui.loaderBottom; }""",
            arg=chat_id, timeout=CHAT_TIMEOUT * 1000)
        # Поля ввода у канала (и чата, из которого вышли) нет — это не ошибка,
        # читать историю можно и так; писать проверяет _writable.
        await page.wait_for_timeout(300)

    async def _writable(self) -> None:
        if not await self._page.locator(MESSAGE_INPUT).count():
            raise RuntimeError("в этот чат писать нельзя: нет поля ввода (канал?)")

    async def _close(self) -> None:
        try:
            await self._page.evaluate("() => { location.hash = '#/chats' }")
        except PlaywrightError:
            pass

    async def _loaded(self, chat_id: str) -> list[Message]:
        rows = await self._page.evaluate(
            """(id) => { const s = window.__store.getState();
                 const rows = s.messages.filter(m => m.groupChatId === id).map(window.__exSlim);
                 const names = {}; for (const r of rows) names[r.sender] = window.__exName(r.sender);
                 return {rows, names}; }""", chat_id)
        items = [self._message(row, rows["names"]) for row in rows["rows"]]
        items.sort(key=lambda m: m.ts)
        return items

    async def history(self, chat_id: str, count: int = 50) -> list[Message]:
        """Последние сообщения чата, от старых к новым. Открытие чата
        помечает его прочитанным — так устроен веб-клиент."""
        async with self._lock:
            try:
                await self._open(chat_id)
                items = await self._loaded(chat_id)
                # Старое подгружается прокруткой ленты к началу, пока список
                # растёт; три пустые попытки подряд — значит, это всё. Чат с
                # непрочитанным страница открывает с нескольких сообщений и
                # дотягивает остальное не сразу — потому и не одна попытка.
                idle = 0
                while len(items) < count and idle < 3:
                    await self._scroll_to_top()
                    more = await self._loaded(chat_id)
                    idle = idle + 1 if len(more) <= len(items) else 0
                    items = more
                return items[-count:]
            finally:
                await self._close()

    async def _scroll_to_top(self) -> None:
        """Прокрутить ленту сообщений к началу и дождаться подгрузки. Лента
        может быть короче экрана (чат открыт с одного непрочитанного) — тогда
        прокручивать нечего, и страницу подталкивают колесо и клавиши."""
        page = self._page
        box = await page.evaluate("""() => { const list = document.querySelector('.infinite-scroll--chat');
            if (!list) return null;
            list.scrollTop = 0;
            list.dispatchEvent(new Event('scroll', {bubbles: true}));
            list.dispatchEvent(new WheelEvent('wheel', {deltaY: -600, bubbles: true, cancelable: true}));
            const r = list.getBoundingClientRect();
            return [r.x + r.width / 2, r.y + r.height / 2]; }""")
        if box:
            await page.mouse.move(box[0], box[1])
            await page.mouse.wheel(0, -20000)
            await page.keyboard.press("PageUp")
        try:
            await page.wait_for_function(
                """() => { const s = window.__store.getState(); const id = s.router.location.pathname.split('/').pop();
                     const ui = s.ui.chats[id]; return !ui || (!ui.loaderTop && ui.state === 'idle'); }""",
                timeout=10000)
        except PlaywrightError:
            pass
        await page.wait_for_timeout(500)

    async def _source_node(self, message: Message):
        await self._open(message.chat_id)
        node = self._page.locator(f'[id="{message.id}"]')
        idle = 0
        count = len(await self._loaded(message.chat_id))
        while not await node.count() and idle < 3 and count < 200:
            await self._scroll_to_top()
            more = len(await self._loaded(message.chat_id))
            idle = idle + 1 if more <= count else 0
            count = more
        return node if await node.count() else None

    async def _can_forward_open(self, message: Message) -> bool:
        if message.deleted:
            return False
        node = await self._source_node(message)
        if node is None:
            return False
        await node.scroll_into_view_if_needed()
        await node.click(button="right")
        item = self._page.locator(
            ".react-contextmenu--visible .react-contextmenu-item:not(.react-contextmenu-item--disabled)"
        ).filter(has=self._page.get_by_text("Переслать", exact=True))
        try:
            return bool(await item.count()) and await item.first.is_visible()
        finally:
            await self._page.keyboard.press("Escape")

    async def can_forward(self, message: Message) -> bool:
        async with self._lock:
            try:
                return await self._can_forward_open(message)
            finally:
                await self._close()

    async def forward(self, message: Message, chat_id: str) -> Message | None:
        self._stop_typing()
        async with self._lock:
            try:
                await self._open(chat_id)
                await self._writable()
                before = {m.id for m in await self._loaded(chat_id)}
                if not await self._can_forward_open(message):
                    return None
                if not await self._page.evaluate(JS_FORWARD, [message.chat_id, message.id, chat_id]):
                    return None
                await self._open(chat_id)
                return await self._sent(chat_id, before, UPLOAD_TIMEOUT, forwarded=True)
            finally:
                await self._close()

    async def _menu(self, chat_id: str, label: str) -> bool:
        """Выбрать пункт в меню чата (правая кнопка по строке списка).
        False — строки чата нет на экране или такого пункта в меню нет."""
        page = self._page
        if not await page.evaluate(JS_TAG_ENTRY, chat_id):
            return False
        await page.locator(f'[data-ex-chat="{chat_id}"]').click(button="right")
        item = page.locator(".react-contextmenu--visible .react-contextmenu-item").filter(
            has=page.get_by_text(label, exact=True))
        try:
            await item.first.click(timeout=3000)
        except PlaywrightError:
            await page.keyboard.press("Escape")
            return False
        return True

    async def mark_read(self, chat_id: str) -> None:
        async with self._lock:
            if await self._menu(chat_id, MENU_READ):
                return
            try:
                await self._open(chat_id)
                await self._page.wait_for_timeout(1000)
            finally:
                await self._close()

    async def set_muted(self, chat_id: str, muted: bool) -> bool:
        """Выключить или включить уведомления чата — как из меню чата."""
        state = "(id) => { const c = window.__store.getState().chats.find(c => c.groupChatId === id); return !!(c && c.chatSettings && c.chatSettings.dnd); }"
        async with self._lock:
            if await self._page.evaluate(state, chat_id) == muted:
                return True
            if not await self._menu(chat_id, MENU_MUTE if muted else MENU_UNMUTE):
                return False
            for _ in range(20):
                await self._page.wait_for_timeout(250)
                if await self._page.evaluate(state, chat_id) == muted:
                    return True
            return False

    async def avatar(self, chat_id: str) -> bytes | None:
        """Аватарка чата (у личного — собеседника): та картинка, что стоит
        в строке чата в списке; None — аватарки нет или строки нет на экране."""
        async with self._lock:
            if not await self._page.evaluate(JS_TAG_ENTRY, chat_id):
                return None
            data = await self._page.evaluate(JS_AVATAR, chat_id)
        return base64.b64decode(data) if data else None

    # --- вложения ---

    async def _blob(self, size: int, after: int, timeout: float, message_id: str) -> bytes | None:
        """Дождаться расшифрованного файла нужного размера и забрать его."""
        page = self._page
        # Equal file sizes do not identify an attachment. Bind the Blob to
        # this message's native file URL, keeping previews and other chats out.
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            seq = await page.evaluate(JS_MESSAGE_BLOB, [size, after, message_id])
            if seq:
                return base64.b64decode(await page.evaluate(JS_BLOB_BYTES, seq))
            await page.wait_for_timeout(300)
        return None

    async def download(self, message: Message, *, max_bytes: int = 0) -> bytes | None:
        """Содержимое вложения. Файл скачивает и расшифровывает сама
        страница — мы нажимаем на сообщение так же, как нажал бы человек."""
        attachment = message.attachment
        if not attachment:
            return None
        if max_bytes:
            check_size(attachment.size, max_bytes)
        if attachment.url:
            origin = await self._page.evaluate("() => 'https://' + window.__store.getState().user.rtsHost")
            response = await self._ctx.request.get(origin + attachment.url)
            if not response.ok:
                return None
            if max_bytes:
                check_size(int(response.headers.get("content-length", 0)), max_bytes)
            data = await response.body()
            if max_bytes:
                check_size(len(data), max_bytes)
            return data
        async with self._lock:
            try:
                page = self._page
                node = await self._source_node(message)
                if node is None:
                    return None
                await node.scroll_into_view_if_needed()
                # Уже расшифрованное (например, недавно проигранное) берём как есть.
                data = await self._blob(attachment.size, 0, 0.5, message.id)
                if data is not None:
                    return data
                if attachment.kind == "voice":
                    button = node.locator(".chat-message-voice__button")
                    await button.click()
                    data = await self._blob(attachment.size, 0, DOWNLOAD_TIMEOUT, message.id)
                    await button.click()        # остановить воспроизведение
                elif attachment.kind in ("image", "video", "video_message"):
                    await node.locator(".chat-message__img-wrp").click()
                    data = await self._blob(attachment.size, 0, DOWNLOAD_TIMEOUT, message.id)
                    await page.keyboard.press("Escape")
                elif await node.locator(".chat-message-file").count():
                    # Документ: страница расшифровывает его и предлагает сохранить.
                    await node.locator(".chat-message-file").click()
                    data = await self._blob(attachment.size, 0, DOWNLOAD_TIMEOUT, message.id)
                else:
                    log.warning("вложение типа %s скачивать не умею", attachment.kind)
                if data is not None and max_bytes:
                    check_size(len(data), max_bytes)
                return data
            finally:
                await self._close()

    # --- «печатает» -----------------------------------------------------

    async def _is_open(self, chat_id: str) -> bool:
        return await self._page.evaluate(
            "(id) => window.__store.getState().router.location.pathname.endsWith(id)", chat_id)

    async def _clear_input(self) -> None:
        page = self._page
        if not await page.locator(MESSAGE_INPUT).count():
            return                              # канал: писать некуда, чистить нечего
        await page.locator(MESSAGE_INPUT).click()
        await page.keyboard.press("Control+A")
        await page.keyboard.press("Backspace")

    def _stop_typing(self) -> None:
        if self._typing is not None:
            self._typing.cancel()
            self._typing = None

    async def set_typing(self, chat_id: str, active: bool) -> None:
        """Показать собеседникам «печатает». Веб-клиент сообщает о наборе,
        только когда в поле ввода открытого чата появляется текст, поэтому
        чат открывается (и считается прочитанным), а в поле раз в несколько
        секунд добавляется точка; перед отправкой и по окончании поле
        очищается."""
        self._stop_typing()
        if active:
            self._typing = asyncio.create_task(self._pulse_typing(chat_id))
            return
        async with self._lock:
            try:
                if await self._is_open(chat_id):
                    await self._clear_input()
            finally:
                await self._close()

    async def _pulse_typing(self, chat_id: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TYPING_MAX
        try:
            while loop.time() < deadline:
                async with self._lock:
                    if not await self._is_open(chat_id):
                        await self._open(chat_id)
                        await self._writable()
                    await self._page.locator(MESSAGE_INPUT).click()
                    await self._page.keyboard.type(".")
                await asyncio.sleep(TYPING_PULSE)
            async with self._lock:
                if await self._is_open(chat_id):
                    await self._clear_input()
                await self._close()
        except (PlaywrightError, RuntimeError) as exc:
            log.debug("«печатает» в eXpress не передано: %s", exc)

    # --- отправка ---

    async def _type(self, text: str) -> None:
        page = self._page
        await page.locator(MESSAGE_INPUT).click()
        for index, line in enumerate(text.split("\n")):
            if index:
                await page.keyboard.press("Shift+Enter")
            if line:
                await page.keyboard.insert_text(line)

    async def _sent(self, chat_id: str, before: set[str], timeout: float,
                    *, forwarded: bool = False) -> Message | None:
        """Дождаться своего нового сообщения в открытом чате."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            await self._page.wait_for_timeout(300)
            for message in reversed(await self._loaded(chat_id)):
                if (message.id not in before and message.outgoing and
                        (not forwarded or (message.raw.get("payload") or {}).get("forward"))):
                    return message
        return None

    async def send(self, chat_id: str, text: str, *, reply_to: Message | None = None) -> Message | None:
        """Отправить текст в чат. Возвращает сообщение, как оно легло в чат,
        или None, если за SEND_TIMEOUT оно там не появилось."""
        text = text.strip("\n")
        if not text:
            return None
        self._stop_typing()
        async with self._lock:
            try:
                await self._open(chat_id)
                await self._writable()
                before = {m.id for m in await self._loaded(chat_id)}
                await self._clear_input()       # остатки «печатает» и черновик
                if reply_to:
                    if reply_to.deleted or reply_to.chat_id != chat_id:
                        return None
                    node = await self._source_node(reply_to)
                    if node is None:
                        return None
                    await node.scroll_into_view_if_needed()
                    await node.click(button="right")
                    item = self._page.locator(
                        ".react-contextmenu--visible .react-contextmenu-item:not(.react-contextmenu-item--disabled)"
                    ).filter(has=self._page.get_by_text("Ответить", exact=True))
                    if not await item.count() or not await item.first.is_visible():
                        await self._page.keyboard.press("Escape")
                        return None
                    await item.first.click()
                    before = {m.id for m in await self._loaded(chat_id)}
                await self._type(text)
                await self._page.keyboard.press("Enter")
                return await self._sent(chat_id, before, SEND_TIMEOUT)
            finally:
                await self._close()

    async def send_file(self, chat_id: str, path: str, caption: str = "",
                        as_document: bool = False) -> Message | None:
        """Отправить файл с подписью. Картинки и видео уходят как медиа,
        остальное (или всё при as_document) — документом."""
        mime = mimetypes.guess_type(path)[0] or ""
        if not as_document and mime in IMAGE_MIMES:
            field = "image-input"
        elif not as_document and mime.startswith("video/"):
            field = "video-input"
        else:
            field = "document-input"
        self._stop_typing()
        async with self._lock:
            try:
                await self._open(chat_id)
                await self._writable()
                page = self._page
                before = {m.id for m in await self._loaded(chat_id)}
                await self._clear_input()
                await page.locator(f'input[id^="{field}"]').set_input_files(path)
                # Картинка открывает экран предпросмотра, документ встаёт в поле ввода.
                await page.wait_for_selector(PENDING_ATTACHMENT, timeout=CHAT_TIMEOUT * 1000)
                if caption.strip("\n"):
                    await self._type(caption.strip("\n"))
                else:
                    await page.locator(MESSAGE_INPUT).click()
                await page.keyboard.press("Enter")
                message = await self._sent(chat_id, before, UPLOAD_TIMEOUT)
                if message is None and await page.locator(PENDING_ATTACHMENT).count():
                    await page.keyboard.press("Escape")     # не оставлять висящий диалог
                return message
            finally:
                await self._close()
