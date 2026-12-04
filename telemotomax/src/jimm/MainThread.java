/*******************************************************************************
 Jimm - Mobile Messaging - J2ME ICQ clone
 Copyright (C) 2005-08  Jimm Project

 This program is free software; you can redistribute it and/or
 modify it under the terms of the GNU General Public License
 as published by the Free Software Foundation; either version 2
 of the License, or (at your option) any later version.

 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 GNU General Public License for more details.

 You should have received a copy of the GNU General Public License
 along with this program; if not, write to the Free Software
 Foundation, Inc., 59 Temple Place - Suite 330, Boston, MA  02111-1307, USA.
 ********************************************************************************
 File: src/jimm/RunnableImpl.java
 Version: ###VERSION###  Date: ###DATE###
 Author(s): Artyomov Denis
 *******************************************************************************/

package jimm;

import javax.microedition.lcdui.*;

import DrawControls.VirtualList;
import jimm.comm.Message;
import jimm.comm.Util;
import jimm.ContactItem;

public class MainThread implements Runnable
{
	private static MainThread _this;
	private static boolean queueScheduled;
	private static Thread uiThread;
	private static final int MAX_QUEUED_EVENTS = 64;
	private static final int MAX_QUEUED_BYTES = 16 * 1024;
	private static final int SCHEDULE_RETRY_MS = 250;
	private static long scheduleRetryAt;
	private static final byte[] taskTypes = new byte[MAX_QUEUED_EVENTS];
	private static final Object[][] taskData = new Object[MAX_QUEUED_EVENTS][];
	private static int queueHead, queuedEvents;
	private static int queuedBytes;
	private static int pendingRefreshes;
	private static long clockMinute = -1;

	final static private int TYPE_ADD_MSG             = 1;
	final static private int TYPE_USER_OFFLINE        = 4;
	final static private int TYPE_UPDATE_CONTACT_LIST = 5;
	final static private int TYPE_SHOW_USER_INFO      = 6;
	final static private int TYPE_UPDATE_CL_CAPTION   = 7;
	final static private int TYPE_USER_IS_TYPING      = 9;
	final static private int TYPE_RESET_CONTACTS      = 10;
	final static private int TYPE_SHOW_TIME           = 11;
	final static private int TYPE_ADD_CONTACT         = 12;
	final static private int TYPE_MESS_DELIVERED      = 15;
	final static private int TYPE_BACK_TO_LAST_SCR    = 19;
	final static private int TYPE_ACTIVATE_CL         = 20;
	final static private int TYPE_ACTIVATE_MM         = 21;
	final static private int TYPE_RESET_LOGIN_TIMER   = 22;
	final static private int TYPE_MESSAGE_REF = 25;
	final static private int TYPE_NATIVE_QUOTE_RESULT = 26;
	final static private int TYPE_PRESENCE_ONLINE = 27;
	final static private int TYPE_PRESENCE_OFFLINE = 28;
	final static private int TYPE_MESS_READ = 29;
	final static private int TYPE_RUN = 30;
	final static private int TYPE_ACTIVATE_SCREEN = 31;

//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
	final static public int TYPE_UPDATE_BUDDYICON    = 24;
//  #sijapp cond.end#


	MainThread()
	{
		_this = this;
	}
	
	private static void addMainThreadTask(int taskId, Object[] data)
	{
		if (taskId < 0 || taskId > TYPE_ACTIVATE_SCREEN) throw new ArrayIndexOutOfBoundsException();
		int bytes = payloadBytes(data);
		// Only clock and caption redraws can share an already queued event.
		int refresh = (taskId == TYPE_SHOW_TIME || taskId == TYPE_UPDATE_CL_CAPTION) ? 1 << taskId : 0;
		for (;;)
		{
			boolean schedule, accepted = false;
			synchronized (taskData)
			{
				if ((pendingRefreshes & refresh) != 0) accepted = true;
				else if (!queueFull(bytes))
				{
					int tail = queueHead + queuedEvents;
					if (tail >= MAX_QUEUED_EVENTS) tail -= MAX_QUEUED_EVENTS;
					taskTypes[tail] = (byte)taskId;
					taskData[tail] = data;
					queuedEvents++;
					queuedBytes += bytes;
					pendingRefreshes |= refresh;
					accepted = true;
				}
				else
				{
					if (Thread.currentThread() == uiThread) throw new OutOfMemoryError();
					// A posted callback wakes us when it consumes a slot, even after a long
					// flip closure. A failed callSerially wakes all waiters to arrange a retry.
					long delay = queueScheduled ? 0 : scheduleRetryAt - System.currentTimeMillis();
					if (queueScheduled || (delay > 0 && delay <= SCHEDULE_RETRY_MS))
					{
						// Zero waits for a signal. The upper bound tolerates clock changes.
						try { taskData.wait(delay); } catch (InterruptedException ignore) {}
						continue;
					}
				}
				schedule = !queueScheduled;
				if (schedule) queueScheduled = true;
			}
			if (schedule) scheduleQueue();
			if (accepted) return;
		}
	}

	private static boolean queueFull(int bytes)
	{
		return queuedEvents == MAX_QUEUED_EVENTS
				|| (bytes > 0 && queuedEvents > 0 && queuedBytes + bytes > MAX_QUEUED_BYTES);
	}

	private static int payloadBytes(Object[] data)
	{
		int bytes = 0;
		if (data != null) for (int i = 0; i < data.length; i++)
		{
			Object item = data[i];
			if (item instanceof byte[]) bytes += ((byte[])item).length;
			else
			{
				String text = item instanceof Message ? ((Message)item).getText() : item instanceof String ? (String)item : null;
				if (text != null) bytes += text.length() * 2;
				if (item instanceof Message)
				{
					byte[] attachment = ((Message)item).getAttachToken();
					if (attachment != null) bytes += attachment.length;
					String name = ((Message)item).getSenderName();
					if (name != null) bytes += name.length() * 2;
				}
			}
		}
		return bytes;
	}

	private static void scheduleQueue()
	{
		try { Jimm.display.callSerially(_this); }
		catch (Throwable failure)
		{
			synchronized (taskData)
			{
				queueScheduled = false;
				scheduleRetryAt = System.currentTimeMillis() + SCHEDULE_RETRY_MS;
				taskData.notifyAll();
			}
		}
	}

	public void run()
	{
		uiThread = Thread.currentThread();
		// Small batches keep key events responsive; no burst-sized snapshot.
		for (int i = 0; i < 16; i++)
		{
			int mode;
			Object[] data;
			synchronized (taskData)
			{
				if (queuedEvents == 0) break;
				mode = taskTypes[queueHead];
				data = taskData[queueHead];
				taskData[queueHead] = null;
				if (++queueHead == MAX_QUEUED_EVENTS) queueHead = 0;
				queuedEvents--;
				queuedBytes = Math.max(0, queuedBytes - payloadBytes(data));
				pendingRefreshes &= ~(1 << mode);
				taskData.notifyAll();
			}
			try
			{
				execureTask(mode, data);
			}
			catch (OutOfMemoryError e) { System.gc(); }
			catch (Throwable e)
			{
				e.printStackTrace();
			}
			// A single bridge presence packet can update 20 contacts and sort
			// their groups. Give MIDP a turn for key events before the next one.
			if (mode == TYPE_PRESENCE_ONLINE || mode == TYPE_PRESENCE_OFFLINE) break;
		}
		boolean more;
		synchronized (taskData)
		{
			more = queuedEvents > 0;
			queueScheduled = more;
			taskData.notifyAll();
		}
		if (more) scheduleQueue();
	}
	
	private static void execureTask(int type, Object[] data) throws JimmException
	{
		// Connection completion, warnings and queued Back events must keep
		// the locked screen until the user unlocks it (PIN or legacy #).
		if ((type == TYPE_BACK_TO_LAST_SCR || type == TYPE_ACTIVATE_CL || type == TYPE_ACTIVATE_MM || type == TYPE_ACTIVATE_SCREEN)
				&& SplashCanvas.locked())
		{
			if (type == TYPE_ACTIVATE_SCREEN) SplashCanvas.deferFlipScreen((JimmScreen)data[0]);
			SplashCanvas.showLockedAlert(type == TYPE_BACK_TO_LAST_SCR || type == TYPE_ACTIVATE_SCREEN ? null : (Alert) data[0]);
			return;
		}
		switch (type)
		{
		case TYPE_PRESENCE_ONLINE:
		case TYPE_PRESENCE_OFFLINE:
			jimm.comm.PresenceUpdate.apply((byte[])data[0], type == TYPE_PRESENCE_ONLINE);
			break;
//#sijapp cond.if target isnot "DEFAULT"#
		case TYPE_USER_IS_TYPING:
			ContactList.BeginTyping((String) data[0], getBoolean(data, 1));
			break;
//#sijapp cond.end#

		case TYPE_ADD_MSG:
			boolean isChecked = ContactList.addMessage((Message) data[0]);
//#sijapp cond.if target isnot "DEFAULT"#
			if (isChecked && MessageAlerts.allowed() && !ContactList.readingChat(((Message) data[0]).getSndrUin())
					&& ContactList.lastAlertAllowed) {
				int duration = Options.vibrationMillis(FlipState.notificationLocked());
				if (duration > 0) Jimm.display.vibrate(duration);
			}
//#sijapp cond.end#			
			break;

		case TYPE_USER_OFFLINE:
			ContactList.update((String) data[0], ContactList.STATUS_OFFLINE);
			break;

		case TYPE_SHOW_USER_INFO:
			JimmUI.showUserInfo((String[]) data[0]);
			break;

		case TYPE_UPDATE_CL_CAPTION:
			//#sijapp cond.if modules_TRAFFIC="true"#
			ContactList.updateTitle(Traffic.getSessionTraffic());
			//#sijapp cond.else#
			//#			ContactList.updateTitle(0);
			//#sijapp cond.end#
			break;

		case TYPE_UPDATE_CONTACT_LIST:
			ContactList.update((String) data[0], getInt(data, 1),
					(byte[]) data[2], (byte[]) data[3], getInt(data, 4),
					getInt(data, 5), getInt(data, 6), getInt(data, 7), getInt(data, 8), getInt(data, 9), getInt(data, 10), getInt(data, 11)
							//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
							,(byte[]) data[12]
							//  #sijapp cond.end#
			);

			break;

		//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
		case TYPE_UPDATE_BUDDYICON:
			try
			{
				ContactList.update((String)data[0], (Image)data[1], (byte[])data[2]);
				JimmUI.updateActiveUserInfo((String)data[0]);
			}
			finally { PhotoViewer.avatarCommitted(); }
			break;
		//  #sijapp cond.end#

		case TYPE_RESET_CONTACTS:
			ContactList.setStatusesOffline();
			break;
			
		case TYPE_SHOW_TIME:
			long minute = System.currentTimeMillis() / 60000;
			if (minute != clockMinute)
			{
				clockMinute = minute;
				VirtualList.setBottomText(Util.getDateString(true));
			}
			JimmUI.checkAutoLock();
			Threads.checkReconnect();
			break;
		case TYPE_RUN:
			((Runnable)data[0]).run();
			break;
		case TYPE_ACTIVATE_SCREEN:
			if (data[0] != null) ((JimmScreen)data[0]).activate();
			else JimmUI.backToLastScreen();
			break;
			
		case TYPE_ADD_CONTACT:
			ContactItem citem = (ContactItem)data[0];
			ContactList.addContactItem(citem);
			ChatHistory.updateChatIfExists(citem);
			break;
			
			
		case TYPE_MESSAGE_REF:
			ChatHistory.setMessageRef((String)data[0], getInt(data, 1), (byte[])data[2]);
			break;
		case TYPE_NATIVE_QUOTE_RESULT:
			((NativeQuote)data[0]).showResult((String)data[1]);
			break;
		case TYPE_MESS_DELIVERED:
			ChatHistory.messageIsDelivered((String)data[0], getInt(data, 1));
			break;
		case TYPE_MESS_READ:
			ChatHistory.messageIsRead((String)data[0], getInt(data, 1));
			break;
			
		case TYPE_BACK_TO_LAST_SCR:
			JimmUI.backToLastScreen();
			break;
			
		case TYPE_ACTIVATE_CL:
			Alert alert = (Alert)data[0];
			if (alert == null) ContactList.activateList();
			else ContactList.activateList(alert);
			break;
			
		case TYPE_ACTIVATE_MM:
			MainMenu.activate((Alert)data[0]);
			break;
			
		case TYPE_RESET_LOGIN_TIMER:
			ContactList.resetLoginTimer();
			break;
		}
	}

	static public void addMainThreadTask(int type, Object obj1)
	{
		addMainThreadTask(type, new Object[] { obj1 });
	}

	static public void addMainThreadTask(int type)
	{
		addMainThreadTask(type, null);
	}

	static public void addMainThreadTask(int type, Object obj1, Object obj2)
	{
		addMainThreadTask(type, new Object[] { obj1, obj2 });
	}

	///////////////////////////////////////////////////////////////////////////

	static public void updateContactListCaption()
	{
		if (ContactList.getVisibleContactListRef().isActive())
			addMainThreadTask(TYPE_UPDATE_CL_CAPTION);
	}

	static public void addMessageSerially(Object message)
	{
		addMainThreadTask(TYPE_ADD_MSG, message);
//#sijapp cond.if target is "MIDP2"#
		if (Options.getBoolean(Options.OPTION_BRING_UP)
//#sijapp cond.if modules_MOTOMAGX="true"#
				&& !((Message)message).isSilent()
//#sijapp cond.end#
				) Jimm.setMinimized(false);
//#sijapp cond.end #
	}

	static public void updateContactList(String uin, int status,
			byte[] internalIP, byte[] externalIP, int dcPort, int dcType,
			int icqProt, int authCookie, int signon, int online, int idle, int regdate
//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
			, byte[] biHash
//#sijapp cond.end#
	)
	{
		Object[] arguments;
//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
		arguments = new Object[13];
//#sijapp cond.else#
		arguments = new Object[12];
//#sijapp cond.end#

		arguments[0] = uin;
		setInt(arguments, 1, status);
		arguments[2] = internalIP;
		arguments[3] = externalIP;
		setInt(arguments, 4, dcPort);
		setInt(arguments, 5, dcType);
		setInt(arguments, 6, icqProt);
		setInt(arguments, 7, authCookie);
		setInt(arguments, 8, signon);
		setInt(arguments, 9, online);
		setInt(arguments, 10, idle);
		setInt(arguments, 11, regdate);
		//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
		arguments[12] = biHash;
		//#sijapp cond.end#

		addMainThreadTask(TYPE_UPDATE_CONTACT_LIST, arguments);
	}

	static public void updatePresence(byte[] packet, boolean online)
	{
		// Retain the immutable SNAC body, rather than copying its TLVs and
		// allocating thirteen arguments/eight boxed integers for each buddy.
		addMainThreadTask(online ? TYPE_PRESENCE_ONLINE : TYPE_PRESENCE_OFFLINE, packet);
	}

	//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
	static public void updateBuddyIcon(String uin, Image image, byte[] biHashOfDone)
	{
		Object[] arguments = new Object[3];

		arguments[0] = uin;
		arguments[1] = image;
		arguments[2] = biHashOfDone;

		addMainThreadTask(TYPE_UPDATE_BUDDYICON, arguments);
	}
	//#sijapp cond.end#

	//#sijapp cond.if target isnot "DEFAULT"#
	static public void BeginTyping(String uin, boolean type)
	{
		Object[] args = new Object[2];
		args[0] = uin;
		setBoolean(args, 1, type);
		addMainThreadTask(TYPE_USER_IS_TYPING, args);
	}

	//#sijapp cond.end#

	static public void resetContactsOffline()
	{
		addMainThreadTask(TYPE_RESET_CONTACTS);
	}
	
	static public void showTime()
	{
		addMainThreadTask(TYPE_SHOW_TIME);
	}

	public static void runSerially(Runnable work) { addMainThreadTask(TYPE_RUN, work); }
	public static void activateScreenMT(JimmScreen screen) { addMainThreadTask(TYPE_ACTIVATE_SCREEN, (Object)screen); }
	
	static public void addContact(ContactItem cItem)
	{
		addMainThreadTask(TYPE_ADD_CONTACT, cItem);
	}
	
	
	public static void setMessageRef(String uin, int messageId, byte[] ref)
	{
		addMainThreadTask(TYPE_MESSAGE_REF, new Object[] {uin, new Integer(messageId), ref});
	}
	public static void nativeQuoteResult(NativeQuote action, String error)
	{
		addMainThreadTask(TYPE_NATIVE_QUOTE_RESULT, new Object[] {action, error});
	}

	static public void messageIsDelevered(String uin, int messId)
	{
		addMainThreadTask(TYPE_MESS_DELIVERED, uin, new Integer(messId));
	}

	static public void messageIsRead(String uin, int messId)
	{
		addMainThreadTask(TYPE_MESS_READ, uin, new Integer(messId));
	}
	
	
	static public void backToLastScreenMT()
	{
		addMainThreadTask(TYPE_BACK_TO_LAST_SCR);
	}
	
	static public void activateContactListMT(Alert alert)
	{
		addMainThreadTask(TYPE_ACTIVATE_CL, alert);
	}
	
	static public void activateMainMenu(Alert alert)
	{
		addMainThreadTask(TYPE_ACTIVATE_MM, alert);
	}
	
	static public void resetLoginTimer()
	{
		addMainThreadTask(TYPE_RESET_LOGIN_TIMER);
	}
	
	static public void showUserInfo(String[] strData)
	{
		addMainThreadTask(TYPE_SHOW_USER_INFO, (Object)strData);
	}
	
	static public void userOffline(String uin)
	{
		addMainThreadTask(TYPE_USER_OFFLINE, uin);
	}

	///////////////////////////////////////////////////////////////////////////
	///////////////////////////////////////////////////////////////////////////
	///////////////////////////////////////////////////////////////////////////

	static public void setBoolean(Object[] data, int index, boolean value)
	{
		data[index] = new Boolean(value);
	}

	static public boolean getBoolean(Object[] data, int index)
	{
		return (data[index] == null) ? false : ((Boolean) data[index])
				.booleanValue();
	}

	static public void setLong(Object[] data, int index, long value)
	{
		data[index] = new Long(value);
	}

	static public long getLong(Object[] data, int index)
	{
		return (data[index] == null) ? 0 : ((Long) data[index]).longValue();
	}

	static public void setInt(Object[] data, int index, int value)
	{
		data[index] = new Integer(value);
	}

	static public int getInt(Object[] data, int index)
	{
		return (data[index] == null) ? 0 : ((Integer) data[index]).intValue();
	}

}
