/*******************************************************************************
 TeleMotoMax - Jimm fork for icq-tg-bridge
 Copyright (C) 2003-08  Jimm Project (RequestBuddyIconAction this is based on)

 This program is free software; you can redistribute it and/or
 modify it under the terms of the GNU General Public License
 as published by the Free Software Foundation; either version 2
 of the License, or (at your option) any later version.

 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 GNU General Public License for more details.
 *******************************************************************************/

package jimm.comm;

import jimm.DebugLog;
import jimm.JimmException;
import jimm.util.ResourceBundle;
import jimm.comm.connections.SOCKETConnection;

/**
 * Fetches something from the bridge over the BART service (family 0x10,
 * the second connection the buddy icons use): a picture attached to a
 * message (type 0x0080, "hash" = the bridge's token) or a chat's history
 * as text (type 0x0081, "hash" = the number of messages). The reply is
 * parsed exactly like the icon reply, so the bridge answers with the very
 * same layout; what the bytes mean is up to the listener.
 */
public class RequestBartAction extends Action implements Icq.BartConnectListener
{
	public static final int BART_PHOTO = 0x0080;
	public static final int BART_HISTORY = 0x0081;
	public static final int BART_VIDEO = 0x0082;
	public static final int BART_VOICE = 0x0083;
	public static final int BART_CHATS = 0x0084;     // весь список чатов моста
	public static final int BART_OPEN = 0x0085;      // вернуть чат на телефон
	public static final int BART_FILE = 0x0086;      // документ по токену, в первой части — имя

	/** Who gets the bytes the service replied with (null on failure). */
	public interface Listener
	{
		void onBart(byte[] data);
	}
	/** A single-part response can be used directly without a payload copy. */
	public interface RangeListener extends Listener
	{
		void onBart(byte[] data, int offset, int length);
	}

	/** History errors may include a readable UTF-8 reason from the bridge. */
	public interface ErrorListener extends Listener
	{
		void onBartError(String message);
	}

	/** A listener that also wants to know how many parts have arrived. */
	public interface ProgressListener extends Listener
	{
		void onBartProgress(int part, int total);
	}

	/**
	 * Слушатель, который забирает части сразу, по одной: ролик или
	 * голосовое так уходят прямо во временный файл, и в куче лежит одна
	 * часть, а не весь клип целиком (до 240 КБ — почти всё, что есть у V3).
	 * Вернул false на первой части — собираем в памяти. Отказ после
	 * начала записи означает ошибку; хвост не является целым файлом.
	 * После последней части приходит onBart(null-или-пусто) через onBartDone.
	 */
	public interface PartSink extends ProgressListener
	{
		boolean onBartPart(byte[] buf, int off, int len, int part, int total);
		void onBartDone(boolean ok);
	}

	public static final int STATE_ERROR = -1;
	public static final int STATE_INIT_DONE = 0;
	public static final int STATE_CONNECTION_ESTB = 1;
	public static final int STATE_CONNECTING = 6;         // Connector.open в своём потоке
	public static final int STATE_CLI_COOKIE_SENT = 2;
	public static final int STATE_CLI_REQ_SENT = 4;
	public static final int STATE_ACTION_DONE = 5;
	public static final int STATE_MAX = 5;

	public int TIMEOUT = 60 * 1000;
	public static final int VIDEO_TIMEOUT = 240 * 1000;   // the clip is transcoded first

	private String uin;
	private int bartType;
	private byte[] token;
	private byte[] clicookie;
	private Listener listener;
	private volatile int state;
	private long lastActivity = System.currentTimeMillis();
	private int nextPart = 1, expectedTotal;
	private boolean active;
	// Replies that come in parts (the clip): collected here until the last one.
	// The buffer is allocated once, by the size of the first part, so the
	// phone does not hold the clip twice while the parts are being joined.
	private byte[] parts;
	private int filled;
	private volatile boolean notified; // слушателю уже сказали, чем кончилось
	private boolean streaming;        // части уходят слушателю по одной
	private int extraFlags;           // свои биты во флагах приметы (0x40 — ссылку на файл)
	private String failureReason;
	private final int requestId = Util.getCounter();
	//#sijapp cond.if modules_CAMERA is "true" #
	private static final int MAX_MEMORY = 2 * 1024 * 1024;
	//#sijapp cond.else#
	//# private static final int MAX_MEMORY = 128 * 1024;
	//#sijapp cond.end#

	public void setFlags(int flags)
	{
		extraFlags = flags;
	}

//#sijapp cond.if modules_MOTOMAGX!="true"#
	/** Retry this same album member once with a JPEG that fits in 96x96 pixels. */
	public RequestBartAction smallerPhoto(Listener recipient)
	{
		final int smallPhoto = 0x08;
		if ((extraFlags & smallPhoto) != 0) return null;
		RequestBartAction next = new RequestBartAction(uin, BART_PHOTO, token, recipient);
		next.setFlags(extraFlags | smallPhoto);
		return next;
	}
//#sijapp cond.end#

	public RequestBartAction(String uin, int bartType, byte[] token, Listener listener)
	{
		super(false, true);
		this.uin = uin;
		this.bartType = bartType;
		this.token = token;
		this.listener = listener;
		// Ролик и голосовое мост сначала перекодирует, потом отдаёт частями —
		// до первой части может пройти больше минуты на GPRS.
		if (bartType == BART_VIDEO || bartType == BART_VOICE || bartType == BART_FILE) TIMEOUT = VIDEO_TIMEOUT;
	}

	protected void init() throws JimmException
	{
		if (notified || state == STATE_ERROR) return;
		if (Icq.bartUsable())
		{
			this.sendRequest();
			this.lastActivity = System.currentTimeMillis();
			return;
		}
		try
		{
			byte[] rbuf = new byte[2];
			Util.putWord(rbuf, 0, 0x0010);
			Packet reqp = new SnacPacket(SnacPacket.CLI_SERVICEREQUEST_FAMILY, SnacPacket.CLI_SERVICEREQUEST_COMMAND, 0x00010004, new byte[0], rbuf);
			Icq.c.sendPacket(reqp);
			this.state = notified ? STATE_ERROR : STATE_INIT_DONE;
		}
		catch (JimmException je)
		{
			this.state = STATE_ERROR;
			throw (new JimmException(100, 50, true));
		}
		this.lastActivity = System.currentTimeMillis();
	}

	private void sendRequest() throws JimmException
	{
		if (notified || state == STATE_ERROR) return;
		byte[] uinRaw = Util.stringToByteArray(this.uin);
		int uinLength = uinRaw.length;
		byte[] buf = new byte[1 + uinLength + 1 + 2 + 1 + 1 + 16];
		Util.putByte(buf, 0, uinLength);
		System.arraycopy(uinRaw, 0, buf, 1, uinLength);
		Util.putByte(buf, 1 + uinLength, 0x01);
		Util.putWord(buf, 2 + uinLength, bartType);
		// Флаги приметы: у Jimm всегда 0x01. Для ролика TeleMotoMax добавляет
		// выбор поворота: 0x20 — всегда боком, 0x10 — никогда, ничего — авто
		// (мост сам смотрит на исходник). Старый мост лишние биты не читает.
		int flags = 0x01 | extraFlags;
		// «Боком»: ролик — по своей настройке, снимок — по своей; флаги те же.
		if (bartType == BART_VIDEO || bartType == BART_PHOTO)
		{
			int mode = jimm.Options.getInt(bartType == BART_VIDEO
					? jimm.Options.OPTION_VIDEO_ROTATE : jimm.Options.OPTION_PHOTO_ROTATE);
			if (mode == 1) flags |= 0x20;
			else if (mode == 2) flags |= 0x10;
		}
		Util.putByte(buf, 4 + uinLength, flags);
		Util.putByte(buf, 5 + uinLength, 0x10);
		System.arraycopy(token, 0, buf, 6 + uinLength, 16);
		SnacPacket request = new SnacPacket(0x0010, 0x0006, requestId, new byte[0], buf);
		try
		{
			if (this.state == STATE_CLI_COOKIE_SENT) Icq.markBartReady();
			Icq.bartC.sendPacket(request);
			Icq.noteBartUse();
		}
		catch (JimmException je)
		{
			this.state = STATE_ERROR;
			Icq.retireBartIfIdle(this);
			throw (new JimmException(je.getErrCode(), 53, true));
		}
		this.state = notified ? STATE_ERROR : STATE_CLI_REQ_SENT;
	}

	protected boolean forward(Packet packet) throws JimmException
	{
		if (notified || state == STATE_ERROR) return false;
		Listener recipient = listener;
		if (recipient == null) return false;
		this.active = true;
		try
		{
			boolean consumed = false;
			switch (this.state)
			{
			case STATE_INIT_DONE:
				if (packet instanceof SnacPacket)
				{
					SnacPacket snacPacket = (SnacPacket) packet;
					// Main-connection packets also reach this action while BART opens.
					if (snacPacket.getFamily() != SnacPacket.SRV_REDIRECT_FAMILY
							|| snacPacket.getCommand() != SnacPacket.SRV_REDIRECT_COMMAND) break;
					byte[] buf = snacPacket.getDataRef();
					String address = null;
					byte[] cookie = null;
					int service = 0x0010;
					int marker = 0;
					while (marker < buf.length)
					{
						if (buf.length - marker < 4) throw new JimmException(133, 0, false);
						int type = Util.getWord(buf, marker);
						int length = Util.getWord(buf, marker + 2);
						marker += 4;
						if (length > buf.length - marker) throw new JimmException(133, 0, false);
						if (type == 0x0005) address = Util.byteArrayToString(buf, marker, length);
						else if (type == 0x0006)
						{
							cookie = new byte[length];
							System.arraycopy(buf, marker, cookie, 0, length);
						}
						else if (type == 0x000D)
						{
							if (length != 2) throw new JimmException(133, 0, false);
							service = Util.getWord(buf, marker);
						}
						marker += length;
					}
					if (service != 0x0010) break;
					if (address == null || address.length() == 0 || cookie == null || cookie.length == 0)
						throw new JimmException(133, 0, false);
					if (address.indexOf(':') < 0) address += ":5190";
					this.clicookie = cookie;
					// Connector.open runs separately so incoming messages keep flowing.
					this.state = STATE_CONNECTING;
					Icq.connectBart(address, this);
					consumed = true;
				}
				break;

			case STATE_CONNECTION_ESTB:
				if (packet instanceof ConnectPacket)
				{
					ConnectPacket connectPacket = (ConnectPacket) packet;
					if (connectPacket.getType() == ConnectPacket.SRV_CLI_HELLO)
					{
						ConnectPacket reply = new ConnectPacket(this.clicookie);
						Icq.bartC.sendPacket(reply);
						this.state = STATE_CLI_COOKIE_SENT;
						consumed = true;
					}
				}
				break;

			case STATE_CLI_COOKIE_SENT:
				if (packet instanceof SnacPacket)
				{
					SnacPacket snacPacket = (SnacPacket) packet;
					if (snacPacket.getFamily() != 0x0001 || snacPacket.getCommand() != 0x0003) break;
					SnacPacket reply = new SnacPacket(SnacPacket.CLI_READY_FAMILY, SnacPacket.CLI_READY_COMMAND, 0x00000000, new byte[0], ConnectAction.CLI_READY_DATA);
					Icq.bartC.sendPacket(reply);
					this.sendRequest();
					this.state = STATE_CLI_REQ_SENT;
					consumed = true;
				}
				break;

			case STATE_CLI_REQ_SENT:
				if (packet instanceof SnacPacket)
				{
					SnacPacket snacPacket = (SnacPacket) packet;
					if ((snacPacket.getFamily() == SnacPacket.SRV_REPLYAVATAR_FAMILY)
							&& (snacPacket.getCommand() == SnacPacket.SRV_REPLYAVATAR_COMMAND))
					{
						// History parameters can match across chats. Also match
						// the request reference; old bridges may echo zero.
						long reference = snacPacket.getReference();
						if (reference != 0 && reference != (requestId & 0xFFFFFFFFL))
						{
							this.active = false;
							return false;
						}
						byte[] buf = snacPacket.getDataRef();   // только читаем
						int marker = 0;
						if (buf.length < 1) throw new JimmException(133, 1, false);
						int uinLength = Util.getByte(buf, marker);
						if (buf.length - uinLength - 1 < 43) throw new JimmException(133, 2, false);
						boolean ownUin = uinLength == this.uin.length();
						for (int i = 0; ownUin && i < uinLength; i++)
							ownUin = Util.getByte(buf, i + 1) == this.uin.charAt(i);
						if (!ownUin) { this.active = false; return false; }
						marker += 1 + uinLength;
						// Ответ службы адресован примете: типу и «хешу» —
						// у нас это токен. Пока идёт одна загрузка, может
						// начаться другая (история и снимок, например), и
						// без этой проверки первое же действие в очереди
						// съедало бы чужой ответ, а его хозяин ждал бы
						// вечно. Чужое не берём — пусть достанется своему.
						Icq.noteBartUse();
						int replyType = Util.getWord(buf, marker);
						int hashLen = Util.getByte(buf, marker + 3);
						if (replyType != this.bartType
								|| hashLen != 16
								|| !Util.byteArrayEquals(buf, marker + 4, this.token, 0, 16))
						{
							this.active = false;
							return false;
						}
						// Flags of the two item blocks carry "part N of M" for
						// replies that do not fit one packet; 1 of 1 otherwise.
						int part = Util.getByte(buf, marker + 2);
						int total = Util.getByte(buf, marker + 2 + 1 + 1 + 16 + 1 + 2);
						marker += 2 + 1 + 1 + 16 + 1 + 2 + 1 + 1 + 16;
						int dataLength = Util.getWord(buf, marker);
						marker += 2;
						if (dataLength > buf.length - marker || total < 1 || part != nextPart
								|| part > total || (expectedTotal != 0 && total != expectedTotal))
							throw new JimmException(133, 3, false);
						expectedTotal = total; nextPart++;
						if (total > 1 && recipient instanceof PartSink
								&& (streaming || parts == null)
								&& ((PartSink) recipient).onBartPart(buf, marker, dataLength, part, total))
						{
							streaming = true;
							buf = null;
							this.lastActivity = System.currentTimeMillis();
							if (part < total)
							{
								this.active = false;
								return true;           // wait for the rest
							}
							notified = true;
							((PartSink) recipient).onBartDone(true);
						}
						else if (streaming)
						{
							// The file already has a prefix. Never deliver its tail as a clip.
							// Storage/cancel is local: keep the shared socket usable for
							// another photo/history request already in flight.
							this.state = STATE_ACTION_DONE;
							this.active = false;
							notified = true;
							((PartSink)recipient).onBartDone(false);
							return true;
						}
						else if (total > 1)
						{
							if (parts == null)
							{
								// Части, кроме последней, одного размера —
								// значит по первой известен весь объём.
								int capacity = dataLength * total;
								if (capacity > MAX_MEMORY || capacity > Runtime.getRuntime().freeMemory() / 2)
									throw new JimmException(120, 5, true);
								parts = new byte[capacity];
								filled = 0;
							}
							if (filled + dataLength > parts.length)
							{
								if (filled + dataLength > MAX_MEMORY
										|| filled + dataLength > Runtime.getRuntime().freeMemory() / 2)
									throw new JimmException(120, 5, true);
								byte[] bigger = new byte[filled + dataLength];
								System.arraycopy(parts, 0, bigger, 0, filled);
								parts = bigger;
							}
							System.arraycopy(buf, marker, parts, filled, dataLength);
							filled += dataLength;
							buf = null;
							if (recipient instanceof ProgressListener)
								((ProgressListener) recipient).onBartProgress(part, total);
							if (part < total)
							{
								this.lastActivity = System.currentTimeMillis();
								this.active = false;
								return true;           // wait for the rest
							}
							byte[] all = parts;
							if (!(recipient instanceof RangeListener) && filled != all.length)
							{
								// Последняя часть короче — отдаём ровно то,
								// что пришло.
								all = new byte[filled];
								System.arraycopy(parts, 0, all, 0, filled);
							}
							parts = null;
							notified = true;
							if (recipient instanceof RangeListener) ((RangeListener) recipient).onBart(all, 0, filled);
							else recipient.onBart(all);
						}
						else
						{
							notified = true;
							if (recipient instanceof RangeListener)
								((RangeListener) recipient).onBart(buf, marker, dataLength);
							else
							{
								byte[] data = new byte[dataLength];
								System.arraycopy(buf, marker, data, 0, dataLength);
								recipient.onBart(data);
							}
							buf = null;
						}
						this.state = STATE_ACTION_DONE;
						consumed = true;
					}
					else if ((snacPacket.getFamily() == SnacPacket.SRV_REPLYAVATAR_FAMILY)
							&& (snacPacket.getCommand() == 0x0001))
					{
						// Concurrent history/photo requests share the BART socket.
						// An error has no attachment token; identify its own request.
						if (snacPacket.getReference() != (requestId & 0xFFFFFFFFL) && snacPacket.getReference() != 0)
						{
							this.active = false;
							return false;
						}
						// Old bridges send only the error code. New ones add
						// TLV 0x9003 with a reason; other listeners keep their contract.
						notified = true;
						if (recipient instanceof ErrorListener)
							((ErrorListener) recipient).onBartError(errorText(snacPacket.getDataRef()));
						else recipient.onBart(null);
						this.state = STATE_ACTION_DONE;
						consumed = true;
					}
				}
				break;
			}
			if (consumed) this.lastActivity = System.currentTimeMillis();
			this.active = false;
			return (consumed);
		}
		catch (JimmException e)
		{
			this.lastActivity = System.currentTimeMillis();
			this.active = false;
			this.state = STATE_ERROR;
			this.failureReason = e.getMessage();
			throw (e);
		}
		finally { if (notified) { listener = null; parts = null; } }
	}

	public boolean isCompleted()
	{
		return (this.state == STATE_ACTION_DONE);
	}

	private static String errorText(byte[] data)
	{
		if (data == null) return null;
		int marker = 2; // standard OSCAR error code
		while (marker + 4 <= data.length)
		{
			int type = Util.getWord(data, marker);
			int len = Util.getWord(data, marker + 2);
			marker += 4;
			if (marker + len > data.length) break;
			if (type == 0x9003 && len > 0)
				return Util.byteArrayToString(data, marker, len, true);
			marker += len;
		}
		return null;
	}

	// Соединение со службой готово (из потока Icq.connectBart).
	public void onBartConnected()
    {
        if (this.state != STATE_CONNECTING) return;
        this.lastActivity = System.currentTimeMillis();
        this.state = STATE_CONNECTION_ESTB;
    }

    public void onBartConnectFailed(JimmException error)
    {
        if (this.state != STATE_CONNECTING) return;
        this.state = STATE_ERROR;
        this.failureReason = error.getMessage();
    }

    public boolean isBartPending() { return !notified && state != STATE_ERROR && state != STATE_ACTION_DONE; }

    public long getDeadline() { return lastActivity + TIMEOUT; }

    public boolean isError()
	{
		if (notified && state != STATE_ACTION_DONE) state = STATE_ERROR;
        if ((state == STATE_INIT_DONE || state == STATE_CONNECTING || state == STATE_CONNECTION_ESTB || state == STATE_CLI_COOKIE_SENT) && Icq.bartUsable())
        {
            try { sendRequest(); } catch (JimmException failure) { state = STATE_ERROR; }
        }

		if ((this.state != STATE_ERROR) && !this.active
				&& (this.lastActivity + this.TIMEOUT < System.currentTimeMillis()))
		{
			this.state = STATE_ERROR;
			this.failureReason = ResourceBundle.getString("media_timeout");
		}
		// Действие с ошибкой просто убирают из очереди, и экран, который ждёт
		// ответа, остался бы с «Загрузка...» навсегда. Поэтому о неудаче
		// говорим сами — один раз — и отпускаем собранные части.
		if (this.state == STATE_ERROR && !this.notified)
		{
			Icq.retireBartIfIdle(this);
			notifyFailure();
		}
		return (this.state == STATE_ERROR);
	}

	public int getProgress()
	{
		return (state > 0) ? 100 * state / STATE_MAX : 0;
	}

	public void onEvent(int eventType)
	{
		switch (eventType)
		{
		case ON_COMPLETE:
			break;
		case ON_CANCEL:
		case ON_ERROR:
			state = STATE_ERROR;
			DebugLog.addText("RequestBartAction ON_ERROR");
			parts = null;
			notifyFailure();
			Icq.retireBartIfIdle(this);
			break;
		}
	}

	private void notifyFailure()
	{
		Listener recipient;
		synchronized (this)
		{
			parts = null;
			if (notified) { listener = null; return; }
			notified = true; recipient = listener; listener = null;
		}
		if (streaming && recipient instanceof PartSink) ((PartSink)recipient).onBartDone(false);
		else if (recipient instanceof ErrorListener) ((ErrorListener)recipient).onBartError(failureReason);
		else if (recipient != null) recipient.onBart(null);
	}
}
