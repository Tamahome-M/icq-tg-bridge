/*******************************************************************************
 Jimm - Mobile Messaging - J2ME ICQ clone
 Copyright (C) 2003-05  Jimm Project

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
 File: src/jimm/comm/Message.java
 Version: ###VERSION###  Date: ###DATE###
 Author(s): Manuel Linsmayer, Andreas Rossbacher
 *******************************************************************************/

package jimm.comm;

import jimm.ContactItem;

public abstract class Message
{

	// Static variables for message type;
	public static final int MESSAGE_TYPE_AUTO = 0x0000;

	public static final int MESSAGE_TYPE_NORM = 0x0001;
	
	public static final int MESSAGE_TYPE_URL  = 0x0004;

	public static final int MESSAGE_TYPE_EXTENDED = 0x001a;

	// Message type
	private int messageType;

	// TeleMotoMax: bridge attached a picture to this message — 16-byte token
	// to fetch it with through the BART service (family 0x10). null if none.
	private byte[] attachToken;
	private int attachKind;          // 1 = photo, 2 = video (preview + clip)

	public byte[] getAttachToken()
	{
		return attachToken;
	}

	public int getAttachKind()
	{
		return attachKind;
	}

	public void setAttachToken(byte[] token)
	{
		attachToken = token;
	}

	public void setAttach(byte[] token, int kind)
	{
		attachToken = token;
		attachKind = kind;
	}

	private byte[] messageRef;
	public byte[] getMessageRef() { return messageRef; }
	public void setMessageRef(byte[] value) { messageRef = value; }

	// Only held until the UI applies it to an unnamed temporary contact.
	private String senderName;
	public String getSenderName() { return senderName; }
	public void setSenderName(String value) { senderName = value; }

//#sijapp cond.if modules_MOTOMAGX="true"#
	// Delivery policy only: no per-row/per-contact copy is retained in the chat.
	private boolean silent;
	public boolean isSilent() { return silent; }
	public void setSilent(boolean value) { silent = value; }
//#sijapp cond.end#

	protected boolean offline;

	// Senders UIN (set for both incoming and outgoing messages)
	private String sndrUin;

	// Receivers UIN (set only for incoming messages)
	private String rcvrUin;

	// Receiver object (set only for outgoing messages)
	protected ContactItem rcvr;

	// Date of dispatch
	private long newDate;
	private boolean outgoingCopy;
	public boolean isOutgoingCopy() { return outgoingCopy; }
	public void setOutgoingCopy(long utc)
	{
		if (utc > 0) { outgoingCopy = true; newDate = Util.gmtTimeToLocalTime(utc); }
	}

	protected Message(long date, String rcvrUin, String sndrUin, int messageType)
	{
		newDate = date;
		this.rcvrUin = rcvrUin;
		this.sndrUin = sndrUin;
		this.messageType = messageType;
	}

	// Returns the senders UIN
	public String getSndrUin()
	{
		return this.sndrUin;
	}

	// Returns the receivers UIN
	public String getRcvrUin()
	{
		if (this.rcvrUin != null)
		{
			return this.rcvrUin;
		} else
		{
			return (this.rcvr
					.getStringValue(ContactItem.CONTACTITEM_UIN));
		}
	}

	// Returns the message type
	public int getMessageType()
	{
		return (this.messageType);
	}

	// Returns the receiver
	public ContactItem getRcvr()
	{
		return (this.rcvr);
	}

	public boolean getOffline()
	{
		return offline;
	}

	public long getNewDate()
	{
		return newDate;
	}
	
	public String getText()
	{
		return null;
	}
	
//#sijapp cond.if modules_ANTISPAM="true"#	
	public boolean needCheckForSpam()
	{
		return false;
	}
//#sijapp cond.end#	

}
