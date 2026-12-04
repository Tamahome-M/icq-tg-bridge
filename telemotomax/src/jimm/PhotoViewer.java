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

import javax.microedition.lcdui.Canvas;
import javax.microedition.lcdui.Command;
import javax.microedition.lcdui.CommandListener;
import javax.microedition.lcdui.Displayable;
import javax.microedition.lcdui.Font;
import javax.microedition.lcdui.Graphics;
import javax.microedition.lcdui.Image;

import jimm.comm.Icq;
import jimm.comm.RequestBartAction;
import jimm.util.ResourceBundle;

/**
 * Full-screen view of a picture attached to a message. The picture lives
 * only while this screen is open: "Back" drops it and the memory with it —
 * a decoded 176x176 image is ~120 KB of the phone's heap, so one at a time.
 */
public class PhotoViewer extends Canvas implements CommandListener, JimmScreen,
		RequestBartAction.ErrorListener, RequestBartAction.RangeListener
{
	private static volatile PhotoViewer current;
	private static final Object decodeLock = new Object();

	private static Avatar pendingAvatar;
	private static boolean avatarBusy;

	private static final class Avatar
	{
		final String uin;
		final byte[] hash, data;
		final int offset, length, session;
		Avatar(String uin, byte[] hash, byte[] data, int offset, int length)
		{
			this.uin = uin; this.hash = hash; this.data = data;
			this.offset = offset; this.length = length; session = Icq.getSessionId();
		}
	}

	public static void decodeAvatar(String uin, byte[] hash, byte[] data, int offset, int length)
	{
		try
		{
			synchronized (PhotoViewer.class) { pendingAvatar = new Avatar(uin, hash, data, offset, length); }
			startAvatar();
		}
		catch (OutOfMemoryError failure) { System.gc(); }
	}

	private static void startAvatar()
	{
		final Avatar job;
		synchronized (PhotoViewer.class)
		{
			if (avatarBusy || pendingAvatar == null) return;
			job = pendingAvatar; pendingAvatar = null; avatarBusy = true;
		}
		try { new Thread() { public void run() {
			boolean queued = false;
			try
			{
				synchronized (decodeLock)
				{
					if (current != null || job.session != Icq.getSessionId()) return;
					ContactList.releaseAvatars(); System.gc();
					Image decoded = Image.createImage(job.data, job.offset, job.length);
					if (current != null || job.session != Icq.getSessionId()) return;
					MainThread.updateBuddyIcon(job.uin, decoded, job.hash);
					queued = true;
				}
			}
			catch (Throwable failure) { System.gc(); }
			finally { if (!queued) avatarCommitted(); }
		} }.start(); }
		catch (Throwable failure) { synchronized (PhotoViewer.class) { avatarBusy = false; pendingAvatar = null; } }
	}

	public static void avatarCommitted()
	{
		synchronized (PhotoViewer.class) { avatarBusy = false; }
		startAvatar();
	}

	private final JimmScreen back;
//#sijapp cond.if modules_MOTOMAGX!="true"#
	private final int session = Icq.getSessionId();
//#sijapp cond.end#
	private volatile Image image;
	private RequestBartAction request;
	private volatile String status;

	private PhotoViewer(JimmScreen back)
	{
		this.back = back;
		setFullScreenMode(true);
		addCommand(JimmUI.cmdBack);
		setCommandListener(this);
	}

	// Opens the viewer and asks the bridge for the picture.
	static public void show(String uin, byte[] token, JimmScreen back)
	{
		if (token != null && token.length > 16)
		{
			new PhotoAlbum(uin, token, back).activate();
			return;
		}
		PhotoViewer viewer = new PhotoViewer(back);
		viewer.status = ResourceBundle.getString("photo_loading");
		PhotoViewer previous = current;
		if (previous != null) previous.dismiss();
		current = viewer;
		Jimm.display.setCurrent(viewer);
		viewer.load(new RequestBartAction(uin, RequestBartAction.BART_PHOTO, token, viewer));
	}

	private synchronized void load(RequestBartAction next)
	{
		if (current != this) return;
		request = next;
		try
		{
			Icq.requestAction(request);
		}
		catch (JimmException e)
		{
			onBartError(e.getMessage());
		}
	}

	// Called from the comm thread when the picture (or a failure) arrives.
	public void onBart(byte[] data)
	{
		onBart(data, 0, data == null ? 0 : data.length);
	}

	public void onBart(byte[] data, final int offset, final int length)
	{
		if (current != this) return;     // screen already left — drop it
		if (data == null)
		{
			onBartError(null);
			return;
		}
		image = null;
		try
		{
			synchronized (PhotoViewer.class)
			{
				if (current != this) return;
				pendingPhoto = new Photo(this, data, offset, length);
			}
			startPhoto();
		}
		catch (Throwable failure) { System.gc(); onBartError(ResourceBundle.getString("photo_memory")); }
	}

	private static final class Photo
	{
		final PhotoViewer viewer;
		final byte[] data;
		final int offset, length;
		Photo(PhotoViewer viewer, byte[] data, int offset, int length)
		{
			this.viewer = viewer; this.data = data; this.offset = offset; this.length = length;
		}
	}
	private static Photo pendingPhoto;
	private static boolean photoBusy;

	private static void discardPhoto(PhotoViewer viewer)
	{
		synchronized (PhotoViewer.class)
		{
			if (pendingPhoto != null && pendingPhoto.viewer == viewer) pendingPhoto = null;
		}
	}

	private static void startPhoto()
	{
		final Photo job;
		synchronized (PhotoViewer.class)
		{
			if (photoBusy || pendingPhoto == null) return;
			job = pendingPhoto; pendingPhoto = null; photoBusy = true;
		}
		try { new Thread() { public void run() {
			try { job.viewer.decode(job.data, job.offset, job.length); }
			catch (Throwable failure) { System.gc(); job.viewer.onBartError(ResourceBundle.getString("photo_memory")); }
			finally
			{
				synchronized (PhotoViewer.class) { photoBusy = false; }
				startPhoto();
			}
		} }.start(); }
		catch (Throwable failure)
		{
			synchronized (PhotoViewer.class) { photoBusy = false; pendingPhoto = null; }
			System.gc(); job.viewer.onBartError(ResourceBundle.getString("photo_memory"));
		}
	}

	private void decode(byte[] raw, int offset, int length)
	{
		synchronized (decodeLock)
		{
			if (current != PhotoViewer.this) return;
			long before = Runtime.getRuntime().freeMemory() / 1024;
			//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
			ContactList.releaseAvatars();
			//#sijapp cond.end#
			System.gc();
			int size = jpegSize(raw, offset, length), width = size >>> 16, height = size & 0xFFFF;
			ConnLog.note("фото: получено " + length + " байт"
					+ (size == 0 ? "" : "; JPEG " + width + "x" + height)
					+ "; свободно " + before + " -> "
					+ (Runtime.getRuntime().freeMemory() / 1024) + " КБ");
			Image img = null;
			String failure = null;
			for (int attempt = 0; attempt < 2; attempt++)
			{
				if (current != PhotoViewer.this) return;
				try
				{
					img = Image.createImage(raw, offset, length);
					break;
				}
				catch (OutOfMemoryError e)
				{
					System.gc();
					ConnLog.note("фото: память JPEG, попытка " + (attempt + 1)
							+ "; свободно " + (Runtime.getRuntime().freeMemory() / 1024)
							+ " КБ" + (e.getMessage() == null ? "" : "; " + e.getMessage()));
					if (attempt == 1)
					{
//#sijapp cond.if modules_MOTOMAGX!="true"#
						if ((width > 96 || height > 96) && retrySmallerPhoto()) return;
//#sijapp cond.end#
						failure = ResourceBundle.getString("photo_memory");
					}
				}
				catch (Throwable e)
				{
					failure = ResourceBundle.getString("photo_format");
					ConnLog.note("фото: JPEG не открыт — " + e.getClass().getName());
					break;
				}
			}
			if (img == null && failure == null) failure = ResourceBundle.getString("photo_format");
			synchronized (this)
			{
				if (current != this) return;
				image = img;
				status = failure;
			}
			if (img != null) ConnLog.note("фото: JPEG открыт");
			repaint();
		}
	}

//#sijapp cond.if modules_MOTOMAGX!="true"#
	private synchronized boolean retrySmallerPhoto()
	{
		if (current != this || request == null || session != Icq.getSessionId()) return false;
		RequestBartAction smaller = request.smallerPhoto(this);
		if (smaller == null) return false;
		ConnLog.note("фото: запрошена уменьшенная копия");
		load(smaller);
		return true;
	}
//#sijapp cond.end#

	// Read the SOF dimensions without allocating or decoding a bitmap.
	private static int jpegSize(byte[] raw)
	{
		return jpegSize(raw, 0, raw.length);
	}

	private static int jpegSize(byte[] raw, int offset, int length)
	{
		if (offset < 0 || length < 4 || offset > raw.length - length
				|| (raw[offset] & 255) != 255 || (raw[offset + 1] & 255) != 0xD8) return 0;
		int at = offset + 2, end = offset + length;
		while (at + 1 < end)
		{
			if ((raw[at++] & 255) != 255) return 0;
			while (at < end && (raw[at] & 255) == 255) at++;
			if (at >= end) return 0;
			int marker = raw[at++] & 255;
			if (marker == 0xDA || marker == 0xD9) return 0;
			if (marker == 1 || (marker >= 0xD0 && marker <= 0xD8)) continue;
			if (at + 2 > end) return 0;
			int segment = ((raw[at] & 255) << 8) | (raw[at + 1] & 255);
			if (segment < 2 || segment > end - at) return 0;
			if (marker >= 0xC0 && marker <= 0xCF && marker != 0xC4 && marker != 0xC8 && marker != 0xCC)
			{
				if (segment < 7) return 0;
				int height = ((raw[at + 3] & 255) << 8) | (raw[at + 4] & 255);
				int width = ((raw[at + 5] & 255) << 8) | (raw[at + 6] & 255);
				return width == 0 || height == 0 ? 0 : (width << 16) | height;
			}
			at += segment;
		}
		return 0;
	}

	public void onBartError(String reason)
	{
		if (current != this) return;
		image = null;
		status = ResourceBundle.getString("photo_download_failed");
		if (reason != null && reason.length() > 0) status += ": " + reason;
		ConnLog.note("фото: " + status);
		repaint();
	}

	protected void paint(Graphics g)
	{
		g.setColor(0x000000);
		g.fillRect(0, 0, getWidth(), getHeight());
		Image picture = image;
		if (picture != null)
		{
			g.drawImage(picture, getWidth() / 2, getHeight() / 2, Graphics.HCENTER | Graphics.VCENTER);
		}
		String text = status;
		if (text != null)
		{
			g.setColor(0xFFFFFF);
			Font font = Font.getFont(Font.FACE_PROPORTIONAL, Font.STYLE_PLAIN, Font.SIZE_SMALL);
			g.setFont(font);
			int width = Math.max(1, getWidth() - 12), lines = 0;
			for (int at = 0; at < text.length();)
			{
				at = nextLine(text, lineEnd(text, font, at, width));
				lines++;
			}
			int y = Math.max(4, (getHeight() - lines * font.getHeight()) / 2);
			for (int at = 0; at < text.length() && y + font.getHeight() <= getHeight();)
			{
				int end = lineEnd(text, font, at, width);
				g.drawString(text.substring(at, end), getWidth() / 2, y, Graphics.HCENTER | Graphics.TOP);
				at = nextLine(text, end);
				y += font.getHeight();
			}
		}
	}

	private static int lineEnd(String text, Font font, int start, int width)
	{
		int end = start, space = -1;
		while (end < text.length() && text.charAt(end) != '\n')
		{
			if (font.substringWidth(text, start, end + 1 - start) > width) break;
			if (text.charAt(end) == ' ') space = end;
			end++;
		}
		if (end == start) return start + 1;
		return end < text.length() && text.charAt(end) != '\n' && space > start ? space : end;
	}

	private static int nextLine(String text, int end)
	{
		while (end < text.length() && text.charAt(end) <= ' ') end++;
		return end;
	}

	// Закрывают только «выбор» (или «5»), «0» и «Назад». Любая другая
	// клавиша просто будит подсветку: на V3 она гаснет быстро, и нажатие
	// «чтобы увидеть», роняющее фото, раздражало.
	protected void keyPressed(int keyCode)
	{
		DrawControls.VirtualList.touch();
		int action = 0;
		try { action = getGameAction(keyCode); } catch (Exception ignore) {}
		if (action == FIRE || keyCode == KEY_NUM5 || keyCode == KEY_NUM0) close();
	}

	protected void pointerPressed(int x, int y)
	{
		close();
	}

	public void commandAction(Command c, Displayable d)
	{
		close();
	}

	private void close()
	{
		if (dismiss()) MainThread.activateScreenMT(back);
	}

	private synchronized boolean dismiss()
	{
		boolean owned = current == this;
		if (owned) current = null;
		image = null;                     // free the picture first
		discardPhoto(this);
		Icq.cancelAction(request);
		request = null;
		return owned;
	}

	public void activate()
	{
		Jimm.display.setCurrent(this);
	}

	public boolean isScreenActive()
	{
		return isShown();
	}
}
