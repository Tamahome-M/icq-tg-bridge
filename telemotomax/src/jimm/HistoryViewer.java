/*******************************************************************************
 TeleMotoMax - Jimm fork for icq-tg-bridge

 This program is free software; you can redistribute it and/or
 modify it under the terms of the GNU General Public License
 as published by the Free Software Foundation; either version 2
 of the License, or (at your option) any later version.

 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 GNU General Public License for more details.
 *******************************************************************************/

package jimm;

import java.util.Vector;

import javax.microedition.lcdui.Command;
import javax.microedition.lcdui.Alert;
import javax.microedition.lcdui.AlertType;
import javax.microedition.lcdui.CommandListener;
import javax.microedition.lcdui.Displayable;
import javax.microedition.lcdui.Font;

import DrawControls.TextList;
import DrawControls.VirtualList;
import DrawControls.VirtualListCommands;
import jimm.comm.Icq;
import jimm.comm.RequestBartAction;
import jimm.comm.Util;
import jimm.util.ResourceBundle;

/**
 * Chat history fetched from the bridge, on its own screen. Unlike "!last",
 * which pours the messages into the chat where they stay in memory, this
 * screen is thrown away on "Back" together with all its text.
 *
 * The bridge sends one record per message: text length (2 bytes), UTF-8
 * text, a flag byte and, if the flag is set, a 16-byte photo token — so a
 * message with a picture can be opened with "Show photo" right here.
 * Bit 0x10 of the flag (bridge 0.72+) adds a 4-byte UIN of the discussion
 * started under the message: "Discussion" opens its history on top.
 */
public class HistoryViewer implements CommandListener, VirtualListCommands, JimmScreen,
		RequestBartAction.ErrorListener, RequestBartAction.RangeListener
{
	private static volatile HistoryViewer current;

	private final JimmScreen back;
	private final String uin;
	private final String name;
	/** Больше строк на экране держать незачем — это память телефона. */
	public static final int MAX_LINES = 200;
	//#sijapp cond.if modules_CAMERA="true"#
	public static final int MAX_ROWS = 1024, MAX_TEXT_BYTES = 32768, PAGE_MESSAGES = 20, MESSAGE_ROWS = 96;
	//#sijapp cond.else#
	//# public static final int MAX_ROWS = 384, MAX_TEXT_BYTES = 16384, PAGE_MESSAGES = 10, MESSAGE_ROWS = 48;
	//#sijapp cond.end#

	static final Command cmdMore = new Command(ResourceBundle.getString("history_more"),
			Command.ITEM, 3);
	static final Command cmdThread = new Command(ResourceBundle.getString("history_thread"),
			Command.ITEM, 4);

	private TextList list;
	private Vector videoUrls = new Vector(); // only the hidden browser URL, never the full text
	private Vector tokens = new Vector();    // per message: contiguous 16-byte attachment tokens or null
	private byte[] kinds = new byte[MAX_LINES]; // one byte per message, without boxed Integers
	private Vector refs = new Vector();
	private Vector threads = new Vector();   // per message: String UIN обсуждения или null
	private short[] textBytes = new short[MAX_LINES], rowCounts = new short[MAX_LINES];
	private volatile RequestBartAction request;
	private boolean suspended, closed;
	private int restoreOffset = -1;
	private int shown;                       // сколько сообщений уже загружено
	private boolean more;                    // осталось ли что подгружать
	private boolean paged;                   // мост ответил с пометкой «есть ещё»
	private boolean exhausted;               // последняя пачка пришла пустой
	private volatile boolean loading;

	private HistoryViewer(JimmScreen back, String uin, String name)
	{
		this.back = back;
		this.uin = uin;
		this.name = name;
	}

	// Opens the screen and asks the bridge for the last N messages (Options).
	static public void show(String uin, String name, JimmScreen back)
	{
		HistoryViewer viewer = new HistoryViewer(back, uin, name);
		current = viewer;
		viewer.build();
		if (back instanceof HistoryViewer) ((HistoryViewer)back).suspend();
		viewer.request();
	}

	// Просит у моста следующую пачку: сколько сообщений и сколько уже
	// показано. Пятый байт «хеша» говорит мосту, что клиент ждёт ответ с
	// пометкой «есть ещё» — старый мост её не приписывает.
	private void request()
	{
		if (loading || closed || current != this || list == null || shown >= MAX_LINES) return;
		try
		{
			loading = true;
			if (tokens.isEmpty()) showStatus(ResourceBundle.getString("history_loading"));
			else list.setCaption(ResourceBundle.getString("history_loading"));
			list.repaint();
			byte[] token = new byte[16];
			int count = Options.getInt(Options.OPTION_HISTORY_COUNT);
			if (count < 1) count = 10;
			count = Math.min(Math.min(count, PAGE_MESSAGES), MAX_LINES - shown);
			Util.putWord(token, 0, count);
			Util.putWord(token, 2, shown);
			Util.putByte(token, 4, 1);
			Util.putDWord(token, 12, Util.getCounter());
			request = new RequestBartAction(uin, RequestBartAction.BART_HISTORY, token, this);
			Icq.requestAction(request);
		}
		catch (JimmException e) { onBartError(e.getMessage()); }
		catch (Throwable failure) { fail(failure, 0); }
	}

	// Last message of a chat that has none yet: asked from the bridge and
	// put into the chat itself, token and all.
	static public void preloadLast(String uin, ChatTextList chat)
	{
		synchronized (ChatHistory.class)
		{
			if (!Icq.isConnected() || chat.messageCount() != 0
					|| chat.contact.getIntValue(ContactItem.CONTACTITEM_STATUS) == ContactList.STATUS_INVISIBLE) return;
			int session = Icq.getSessionId();
			if (chat.preloadRequest != 0 && chat.preloadSession == session) return;
			int request = Util.getCounter();
			if (request == 0) request = Util.getCounter();
			chat.preloadRequest = request;
			chat.preloadSession = session;
			Preload into;
			try { into = new Preload(uin, request, session); }
			catch (OutOfMemoryError e) { chat.preloadRequest = 0; return; }
			try
			{
				byte[] token = new byte[16];
				Util.putWord(token, 0, 1);
				// The bridge ignores these unused parameter bytes and echoes
				// the entire token. Even legacy zero-reference replies stay unique.
				Util.putDWord(token, 12, request);
				Icq.requestAction(new RequestBartAction(uin, RequestBartAction.BART_HISTORY, token, into));
			}
			catch (JimmException e) { into.onBartError(e.getMessage()); }
			catch (OutOfMemoryError e) { into.abandon(); }
		}
	}

	// Retain only the UIN and request/session numbers, not a closed chat's rows.
	private static final class Preload implements RequestBartAction.RangeListener,
			RequestBartAction.ErrorListener, Runnable
	{
		private final String uin;
		private final int request, session;
		private byte[] data;
		private int offset, length;
		private String error;
		private boolean received;
		Preload(String uin, int request, int session)
		{ this.uin = uin; this.request = request; this.session = session; }
		public void onBart(byte[] data) { onBart(data, 0, data == null ? 0 : data.length); }
		public void onBart(byte[] data, int offset, int length) { receive(data, offset, length, null); }
		public void onBartError(String message) { receive(null, 0, 0, message); }

		private ChatTextList target()
		{
			ChatTextList chat = ChatHistory.getChatHistoryAt(uin);
			return chat != null && chat.preloadRequest == request && chat.preloadSession == session
					&& Icq.getSessionId() == session ? chat : null;
		}
		private void abandon()
		{
			data = null; error = null;
			synchronized (ChatHistory.class)
			{
				ChatTextList chat = target();
				if (chat != null) chat.preloadRequest = 0;
			}
		}
		private synchronized void receive(byte[] data, int offset, int length, String error)
		{
			if (received) return;
			received = true;
			synchronized (ChatHistory.class)
			{
				ChatTextList chat = target();
				if (chat == null) return;
				if (chat.messageCount() != 0) { chat.preloadRequest = 0; return; }
			}
			this.data = data; this.offset = offset; this.length = length; this.error = error;
			try { Jimm.display.callSerially(this); }
			catch (OutOfMemoryError e) { abandon(); }
			catch (Exception e) { abandon(); }
		}
		public void run()
		{
			byte[] bytes = data; data = null;
			synchronized (ChatHistory.class)
			{
				ChatTextList chat = target();
				if (chat == null) { error = null; return; }
				chat.preloadRequest = 0;
				if (chat.messageCount() != 0) { error = null; return; }
				try
				{
					if (bytes == null) { failure(chat, error); return; }
					if (offset < 0 || length < 0 || offset > bytes.length - length)
						throw new IllegalArgumentException("history range");
					int end = offset + length, start = historyStart(bytes, offset, end);
					int count = recordCount(bytes, start, end);
					if (count == 0) return;
					if (count != 1) throw new IllegalArgumentException("last history record");
					int len = Util.getWord(bytes, start);
					String text = Util.byteArrayToString(bytes, start + 2, len, true);
					int flag = Util.getByte(bytes, start + 2 + len), marker = start + 3 + len;
					byte[] attach = null, ref = null;
					if ((flag & 1) != 0)
					{
						int size = tokenBytes(bytes, marker, end, flag);
						if ((flag & 0x40) != 0) marker++;
						attach = new byte[size];
						System.arraycopy(bytes, marker, attach, 0, size); marker += size;
					}
					String thread = null;
					if ((flag & 0x10) != 0) { thread = String.valueOf(Util.getDWord(bytes, marker)); marker += 4; }
					if ((flag & 0x20) != 0)
					{
						ref = new byte[8]; System.arraycopy(bytes, marker, ref, 0, 8);
					}
					int kind = (flag & 6) == 6 ? 4 : (flag & 4) != 0 ? 3 : (flag & 2) != 0 ? 2 : 1;
					ChatHistory.addHistoryLine(uin, text, attach, kind, thread, ref, (flag & 8) == 0);
				}
				catch (OutOfMemoryError e) { failure(chat, null); }
				catch (Exception e) { failure(chat, null); }
				finally { error = null; }
			}
		}
		private static void failure(ChatTextList chat, String error)
		{
			try
			{
				if (chat.messageCount() == 0) chat.textList.clear();
				if (!chat.isVisible()) return;
				String title = ResourceBundle.getString("history_failed");
				Alert alert = new Alert(title, error == null ? title : error, null, AlertType.ERROR);
				alert.setTimeout(Alert.FOREVER);
				Jimm.display.setCurrent(alert, Jimm.display.getCurrent());
			}
			catch (OutOfMemoryError ignore) {}
			catch (Exception ignore) {}
		}
	}

	private void build()
	{
		list = new TextList(null);
		JimmUI.setColorScheme(list, false, -1, true);
		list.setCaption(name);
		list.addCommandEx(JimmUI.cmdBack, VirtualList.MENU_TYPE_LEFT_BAR);
		// Правая софт-клавиша с меню: в него попадают «Ещё», «Показать фото»
		// и «Прослушать» — без неё они некуда было бы нажать.
		list.addCommandEx(JimmUI.cmdMenu, VirtualList.MENU_TYPE_RIGHT_BAR);
		list.setCommandListener(this);
		list.setVLCommands(this);
		list.activate(Jimm.display);
	}

	private void showStatus(String text)
	{
		list.clear();
		JimmUI.addMessageText(list, text, list.getTextColor(), -1);
	}

	// Format only the incoming page; existing TextLines are retained as-is.
	private static int appendLine(TextList page, String line, int kind, int index)
	{
		boolean mine = kind >= 8;
		int linkStart = VideoLink.start(line);
		if (VideoLink.isAudio(line, linkStart)) line = VideoLink.visibleText(line, linkStart);
		// Строка от моста — «[дд.мм чч:мм] Кто: текст». Заголовок с
		// именем и временем красим, как в чате (свои одним цветом,
		// чужие другим), а сам текст выводим тем же способом, что и
		// сообщения в переписке: обычным цветом и со смайлами.
		int cut = -1;
		int close = line.indexOf("] ");
		int newline = line.indexOf('\n');
		// Ссылка видео может стоять перед строкой с датой/автором.
		// Заголовок ищем только в первой строке, иначе URL попадал
		// в красный текст заголовка и обходил скрытие адреса.
		if (close > 0 && (newline < 0 || close < newline))
		{
			cut = line.indexOf(": ", close);
			if (newline >= 0 && cut >= newline) cut = -1;
		}
		if (cut > 0 && cut + 2 <= line.length())
		{
			page.addBigText(line.substring(0, cut + 1),
				ChatTextList.getInOutColor(!mine), Font.STYLE_BOLD, index);
			// Перевод строки обязателен: без него текст дописывается в
			// строку заголовка, и то, что в неё уже не влезает, уходит
			// за край экрана — от «текст для проверки» оставалось
			// «проверки». В чате перенос делается ровно так же.
			page.doCRLF(index);
			JimmUI.addMessageText(page, line.substring(cut + 2),
				page.getTextColor(), index);
		}
		else
		{
			JimmUI.addMessageText(page, line, page.getTextColor(), index);
		}
		return linkStart;
	}

	// Called from the comm thread with the history records or null. Parsing
	// and laying out the messages runs on a thread of its own, so the comm
	// thread that called us is not held up while the list is built.
	public void onBart(byte[] data)
	{
		onBart(data, 0, data == null ? 0 : data.length);
	}

	public void onBart(byte[] data, int offset, int length)
	{
		receive(data, offset, length, null);
	}

	public void onBartError(String message)
	{
		receive(null, 0, 0, message);
	}

	// Drop the worker's raw-buffer reference before formatting is committed.
	// A captured final byte[] in an anonymous thread would retain it longer.
	private final class PageJob extends Thread
	{
		byte[] data;
		final int offset, length;
		final String error;
		PageJob(byte[] data, int offset, int length, String error)
		{ this.data = data; this.offset = offset; this.length = length; this.error = error; }
		public void run()
		{
			try { render(this); }
			catch (Throwable t) { data = null; fail(t, length); }
		}
	}

	private void receive(byte[] data, int offset, int length, String error)
	{
		if (current != this || list == null) { loading = false; return; }
		request = null;
		try { new PageJob(data, offset, length, error).start(); }
		catch (Throwable failure) { loading = false; try { fail(failure, length); } catch (Throwable ignore) {} }
	}

	private void fail(Throwable t, int size)
	{
		loading = false;
		String type = t.getClass().getName();
		int dot = type.lastIndexOf('.');
		if (dot >= 0) type = type.substring(dot + 1);
		String reason = ResourceBundle.getString("history_failed") + " " + type;
		if (size > 0) reason += " (" + size + " " + ResourceBundle.getString("bytes") + ")";
		synchronized (this)
		{
			if (current != this || list == null) return;
			showFailure(reason);
		}
	}

	private void showFailure(String error)
	{
		loading = false;
		if (tokens.isEmpty()) showStatus(ResourceBundle.getString("history_failed")
				+ (error == null ? "" : ": " + error));
		list.setCaption(name + (tokens.size() > 0 ? " (" + tokens.size() + ")" : ""));
		checkMore();
		checkPhoto();
		list.repaint();
		if (error != null && list.isActive())
		{
			Alert alert = new Alert(ResourceBundle.getString("history_failed"), error, null, AlertType.ERROR);
			alert.setTimeout(Alert.FOREVER);
			Jimm.display.setCurrent(alert, Jimm.display.getCurrent());
		}
	}

	private void render(byte[] data)
	{
		render(new PageJob(data, 0, data == null ? 0 : data.length, null));
	}

	private void render(PageJob job)
	{
		byte[] data = job.data;
		job.data = null;
		TextList target = list;
		if (current != this || target == null) { loading = false; return; }
		if (data == null)
		{
			synchronized (this) { if (current == this && list == target) showFailure(job.error); }
			return;
		}
		int end = job.offset + job.length;
		if (job.offset < 0 || job.length < 0 || job.offset > data.length - job.length)
			throw new IllegalArgumentException("history range");
		int start = historyStart(data, job.offset, end);
		int received = recordCount(data, start, end);
		int available = Math.min(Math.min(received, MAX_LINES - shown), PAGE_MESSAGES);
		boolean pageMore = start > job.offset && Util.getByte(data, start - 1) != 0;
		// Locate only the newest requested records. Decode in reverse so a
		// page shortened by its byte/row budget advances by exactly its suffix.
		int[] positions = new int[available];
		int marker = start, skipped = received - available;
		for (int i = 0; i < received; i++)
		{
			if (i >= skipped) positions[i - skipped] = marker;
			int len = Util.getWord(data, marker); marker += 2 + len;
			int flag = Util.getByte(data, marker++);
			marker += tokenBytes(data, marker, end, flag) + ((flag & 0x40) != 0 ? 1 : 0);
			if ((flag & 0x10) != 0) marker += 4;
			if ((flag & 0x20) != 0) marker += 8;
		}
		TextList page = new TextList(null);
		JimmUI.setColorScheme(page, false, -1, true);
		page.lock();
		Vector newTokens = new Vector(available), newThreads = new Vector(available);
		Vector newRefs = new Vector(available), newUrls = new Vector(available);
		byte[] newKinds = new byte[available];
		short[] newBytes = new short[available], newRows = new short[available];
		int count = 0, bytes = 0;
		for (int i = available - 1; i >= 0; i--)
		{
			if (current != this || list != target) { loading = false; return; }
			marker = positions[i];
			int len = Util.getWord(data, marker), textAt = marker + 2;
			if (count > 0 && bytes + len > MAX_TEXT_BYTES / 2) break;
			marker = textAt + len;
			int flag = Util.getByte(data, marker++);
			int tokenSize = tokenBytes(data, marker, end, flag);
			if ((flag & 0x40) != 0) marker++;
			int tokenAt = marker;
			marker += tokenSize;
			int threadAt = marker;
			if ((flag & 0x10) != 0) marker += 4;
			int refAt = marker;
			String text = Util.byteArrayToString(data, textAt, len, true);
			int kind = ((flag & 6) == 6) ? 4 : ((flag & 4) != 0 ? 3 : ((flag & 2) != 0 ? 2 : 1));
			if ((flag & 8) != 0) kind += 8;
			TextList one = new TextList(null);
			JimmUI.setColorScheme(one, false, -1, true);
			one.lock(); one.setLineLimit(MESSAGE_ROWS);
			int linkStart = appendLine(one, text, kind, 0);
			if (one.wasTruncated())
			{
				one.setLineLimit(0); one.doCRLF(0);
				one.addBigText("…", one.getTextColor(), Font.STYLE_PLAIN, 0); one.doCRLF(0);
			}
			int rows = one.getSize();
			if (count > 0 && page.getSize() + rows > MAX_ROWS / 2) break;
			byte[] token = null, ref = null;
			if (tokenSize > 0) { token = new byte[tokenSize]; System.arraycopy(data, tokenAt, token, 0, tokenSize); }
			if ((flag & 0x20) != 0) { ref = new byte[8]; System.arraycopy(data, refAt, ref, 0, 8); }
			page.prependFrom(one, 1);
			newTokens.insertElementAt(token, 0); newRefs.insertElementAt(ref, 0);
			newThreads.insertElementAt((flag & 0x10) == 0 ? null : String.valueOf(Util.getDWord(data, threadAt)), 0);
			newUrls.insertElementAt(VideoLink.url(text, linkStart), 0);
			if (VideoLink.isAudio(text, linkStart)) kind |= 16;
			System.arraycopy(newKinds, 0, newKinds, 1, count);
			System.arraycopy(newBytes, 0, newBytes, 1, count);
			System.arraycopy(newRows, 0, newRows, 1, count);
			newKinds[0] = (byte)kind; newBytes[0] = (short)len; newRows[0] = (short)rows;
			bytes += len; count++;
		}
		data = null;
		synchronized (this)
		{
			if (current != this || list != target) { loading = false; return; }
			boolean first = tokens.isEmpty();
			int retain = 0, rows = page.getSize();
			while (retain < tokens.size() && retain + count < MAX_LINES
					&& bytes + textBytes[retain] <= MAX_TEXT_BYTES && rows + rowCounts[retain] <= MAX_ROWS)
			{ bytes += textBytes[retain]; rows += rowCounts[retain++]; }
			target.lock();
			try
			{
				int capacity = retain + count;
				tokens.ensureCapacity(capacity); threads.ensureCapacity(capacity);
				refs.ensureCapacity(capacity); videoUrls.ensureCapacity(capacity);
				if (count > 0)
				{
					// The line-array allocation succeeds before any previous rows
					// or metadata are discarded. Retained rows are never reformatted.
					target.prependFrom(page, count, first ? 0 : retain);
					tokens.setSize(retain); threads.setSize(retain); refs.setSize(retain); videoUrls.setSize(retain);
					System.arraycopy(kinds, 0, kinds, count, retain);
					System.arraycopy(textBytes, 0, textBytes, count, retain);
					System.arraycopy(rowCounts, 0, rowCounts, count, retain);
					System.arraycopy(newKinds, 0, kinds, 0, count);
					System.arraycopy(newBytes, 0, textBytes, 0, count);
					System.arraycopy(newRows, 0, rowCounts, 0, count);
					for (int i = count - 1; i >= 0; i--)
					{
						tokens.insertElementAt(newTokens.elementAt(i), 0);
						threads.insertElementAt(newThreads.elementAt(i), 0);
						refs.insertElementAt(newRefs.elementAt(i), 0);
						videoUrls.insertElementAt(newUrls.elementAt(i), 0);
					}
					shown += count;
				}
				else if (first) showStatus(ResourceBundle.getString("history_empty"));
				paged = start > job.offset;
				more = received > 0 && (pageMore || count < received);
				if (received == 0) exhausted = true;
				target.setCaption(name + (tokens.size() > 0 ? " (" + tokens.size() + ")" : ""));
				if (count > 0) target.setTopItem(first ? target.getSize() : 0);
				if (restoreOffset >= 0 && count > 0)
				{ target.selectTextByIndex(Math.max(0, Math.min(tokens.size() - 1, shown - 1 - restoreOffset))); restoreOffset = -1; }
				loading = false;
				checkMore(); checkPhoto();
			}
			finally { target.unlock(); }
		}
	}

	private static int historyStart(byte[] data, int offset, int end)
	{
		if (offset == end) return offset;
		boolean marked = Util.getByte(data, offset) == 0xFF;
		if (marked && end - offset == 2) return offset + 2;
		if (end - offset == 1 && Util.getByte(data, offset) <= 1) return end;
		for (int i = 0; i < 3; i++)
		{
			int start = offset + (marked ? (i == 0 ? 2 : i == 1 ? 1 : 0) : i);
			if (start <= end && recordCount(data, start, end) > 0) return start;
		}
		throw new IllegalArgumentException("history records");
	}

	private static boolean fits(byte[] data, int start)
	{
		return recordCount(data, start, data.length) > 0;
	}

	// Album records carry a count before the ordinary 16-byte photo tokens.
	private static int tokenBytes(byte[] data, int marker, int end, int flag)
	{
		if ((flag & 0x80) != 0 || ((flag & 6) != 0 && (flag & 1) == 0)) return -1;
		if ((flag & 0x40) == 0) return (flag & 1) == 0 ? 0 : 16;
		if ((flag & 7) != 1 || marker >= end) return -1;
		int count = Util.getByte(data, marker);
		return count >= 2 && count <= 10 ? count * 16 : -1;
	}

	// Validate the entire record range before any displayed history is changed.
	private static int recordCount(byte[] data, int start, int end)
	{
		int marker = start, records = 0;
		while (marker + 3 <= end)
		{
			int len = Util.getWord(data, marker);
			marker += 2;
			if (len == 0 || len > 4000 || marker + len + 1 > end) return -1;
			marker += len;
			int flag = Util.getByte(data, marker++);
			int size = tokenBytes(data, marker, end, flag);
			if (size < 0) return -1;
			marker += size + ((flag & 0x40) != 0 ? 1 : 0);
			if ((flag & 0x10) != 0) marker += 4;
			if ((flag & 0x20) != 0) marker += 8;
			if (marker > end) return -1;
			records++;
		}
		return marker == end ? records : -1;
	}

	// «Ещё» показываем, пока есть что просить. Мост с пометкой сам говорит,
	// осталось ли; мост постарше её не шлёт — тогда предлагаем, пока
	// очередная пачка не придёт пустой.
	private void checkMore()
	{
		list.removeCommandEx(cmdMore);
		boolean worth = paged ? more : !exhausted;
		if (worth && shown < MAX_LINES)
			list.addCommandEx(cmdMore, VirtualList.MENU_TYPE_RIGHT);
	}

	private byte[] currentToken()
	{
		int index = list.getCurrTextIndex();
		if (index < 0 || index >= tokens.size()) return null;
		return (byte[]) tokens.elementAt(index);
	}

	private String currentThread()
	{
		int index = list.getCurrTextIndex();
		if (index < 0 || index >= threads.size()) return null;
		return (String) threads.elementAt(index);
	}

	private String currentVideoUrl()
	{
		int index = list.getCurrTextIndex();
		return index < 0 || index >= videoUrls.size() ? null : (String) videoUrls.elementAt(index);
	}

	private int currentKind()
	{
		int index = list.getCurrTextIndex();
		if (index < 0 || index >= tokens.size()) return 0;
		return kinds[index] & 7;   // без пометки «моё»
	}

	private boolean isMusic()
	{
		if (list == null) return false;
		int index = list.getCurrTextIndex();
		return index >= 0 && index < videoUrls.size() && (kinds[index] & 16) != 0;
	}

	private byte[] currentRef()
	{
		int index = list.getCurrTextIndex();
		return index < 0 || index >= refs.size() ? null : (byte[])refs.elementAt(index);
	}
	public static void refreshQuoteMenu()
	{
		if (current != null && current.list != null) NativeQuote.updateMenu(current.list, current.currentRef());
	}

	private void checkPhoto()
	{
		NativeQuote.updateMenu(list, currentRef());
		list.removeCommandEx(ChatTextList.cmdShowPhoto);
		list.removeCommandEx(ChatTextList.cmdPlayVideo);
		list.removeCommandEx(ChatTextList.cmdPlayVoice);
		list.removeCommandEx(ChatTextList.cmdFullAudio);
//#sijapp cond.if modules_CAMERA="true"#
		list.removeCommandEx(ChatTextList.cmdGetFile);
//#sijapp cond.end#
		list.removeCommandEx(cmdThread);
		if (currentThread() != null) list.addCommandEx(cmdThread, VirtualList.MENU_TYPE_RIGHT);
		if (currentVideoUrl() != null)
			list.addCommandEx(isMusic() ? ChatTextList.cmdFullAudio : ChatTextList.cmdPlayVideo,
					VirtualList.MENU_TYPE_RIGHT);
		if (currentToken() != null)
		{
			int kind = currentKind();
			// У голосового и файла картинки нет — только своё действие.
			if (kind == 1 || kind == 2) list.addCommandEx(ChatTextList.cmdShowPhoto, VirtualList.MENU_TYPE_RIGHT);
			if (kind == 2 && currentVideoUrl() == null) list.addCommandEx(ChatTextList.cmdPlayVideo, VirtualList.MENU_TYPE_RIGHT);
			if (VideoLink.canPlayAudio(kind, isMusic())) list.addCommandEx(ChatTextList.cmdPlayVoice, VirtualList.MENU_TYPE_RIGHT);
//#sijapp cond.if modules_CAMERA="true"#
			if (kind == 4) list.addCommandEx(ChatTextList.cmdGetFile, VirtualList.MENU_TYPE_RIGHT);
//#sijapp cond.end#
		}
	}

	public void vlCursorMoved(VirtualList sender)
	{
		checkPhoto();
	}

	// Выбор записи открывает то, что к ней приложено: снимок, ролик или
	// голосовое.
	public void vlItemClicked(VirtualList sender)
	{
		String videoUrl = currentVideoUrl();
		byte[] token = currentToken();
		if (isMusic())
		{
			if (token != null && VideoLink.canPlayAudio(currentKind(), true)) MediaPlayer.showVoice(uin, token, this);
			else if (videoUrl != null) VideoLink.open(videoUrl);
			return;
		}
		if (videoUrl != null || (token != null && currentKind() == 2))
		{
			VideoMenu.show(uin, token, videoUrl, this);
			return;
		}
		if (token == null)
		{
			// Без вложения выбор записи открывает обсуждение под ней, если есть.
			String thread = currentThread();
			if (thread != null) HistoryViewer.show(thread, name, this);
			return;
		}
		int kind = currentKind();
//#sijapp cond.if modules_CAMERA="true"#
		if (kind == 4) { FileDownloader.show(uin, token, this); return; }
//#sijapp cond.end#
		if (kind == 3) MediaPlayer.showVoice(uin, token, this);
		else PhotoViewer.show(uin, token, this);
	}

	public void vlKeyPress(VirtualList sender, int keyCode, int type) {}

	public void commandAction(Command c, Displayable d)
	{
		if (c == NativeQuote.cmdSelect) { NativeQuote.select(uin, currentRef()); return; }
		if (c == NativeQuote.cmdPaste) { NativeQuote.paste(uin); return; }
//#sijapp cond.if modules_CAMERA="true"#
		if (c == ChatTextList.cmdGetFile)
		{
			byte[] token = currentToken();
			if (token != null) FileDownloader.show(uin, token, this);
			return;
		}
//#sijapp cond.end#
		if (c == ChatTextList.cmdShowPhoto)
		{
			byte[] token = currentToken();
			if (token != null) PhotoViewer.show(uin, token, this);
			return;
		}
		if (c == ChatTextList.cmdPlayVideo)
		{
			String videoUrl = currentVideoUrl();
			byte[] token = currentToken();
			VideoMenu.show(uin, token, videoUrl, this);
			return;
		}
		if (c == ChatTextList.cmdPlayVoice)
		{
			byte[] token = currentToken();
			if (token != null) MediaPlayer.showVoice(uin, token, this);
			return;
		}
		if (c == ChatTextList.cmdFullAudio)
		{
			if (isMusic() && currentVideoUrl() != null) VideoLink.open(currentVideoUrl());
			return;
		}
		if (c == cmdMore)
		{
			request();
			return;
		}
		if (c == cmdThread)
		{
			String thread = currentThread();
			if (thread != null) HistoryViewer.show(thread, name, this);
			return;
		}
		RequestBartAction pending;
		synchronized (this)
		{
			if (closed) return;
			closed = true; suspended = false;
			if (current == this) current = null;
			pending = releasePage();
		}
		Icq.cancelAction(pending);
		if (back != null) back.activate();
		else JimmUI.backToLastScreen();
	}

	private RequestBartAction releasePage()
	{
		loading = false;
		RequestBartAction pending = request; request = null;
		if (list != null) list.clear();
		list = null; videoUrls = null; tokens = null; kinds = null;
		threads = null; refs = null; textBytes = rowCounts = null;
		return pending;
	}

	private void suspend()
	{
		RequestBartAction pending;
		synchronized (this)
		{
			int index = list == null ? -1 : list.getCurrTextIndex();
			if (index < 0) index = 0;
			restoreOffset = Math.max(0, shown - 1 - index);
			pending = releasePage(); suspended = true;
		}
		Icq.cancelAction(pending);
	}

	public void activate()
	{
		if (closed) return;
		if (suspended)
		{
			tokens = new Vector(); threads = new Vector(); refs = new Vector(); videoUrls = new Vector();
			kinds = new byte[MAX_LINES]; textBytes = new short[MAX_LINES]; rowCounts = new short[MAX_LINES];
			shown = Math.max(0, restoreOffset - PAGE_MESSAGES / 2);
			suspended = false; exhausted = paged = more = false;
			current = this; build(); request();
		}
		else if (list != null)
		{
			current = this;
			if (!loading) list.setCaption(name + (tokens.size() > 0 ? " (" + tokens.size() + ")" : ""));
			list.activate(Jimm.display);
		}
	}

	public boolean isScreenActive()
	{
		return list != null && list.isActive();
	}
}
