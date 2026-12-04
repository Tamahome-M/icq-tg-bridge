/*******************************************************************************
 Library of additional graphical screens for J2ME applications
 Copyright (C) 2003-08  Jimm Project

 This library is free software; you can redistribute it and/or
 modify it under the terms of the GNU Lesser General Public
 License as published by the Free Software Foundation; either
 version 2.1 of the License, or (at your option) any later version.

 This library is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
 Lesser General Public License for more details.

 You should have received a copy of the GNU Lesser General Public
 License along with this library; if not, write to the Free Software
 Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301  USA
********************************************************************************
 File: src/jimm/comm/connections/Connection.java
 Version: ###VERSION###  Date: ###DATE###
 Author(s): Andreas Rossbacher
*******************************************************************************/

package jimm.comm.connections;

import java.util.Random;
import java.util.Vector;
import jimm.JimmException;
import jimm.comm.Packet;
//#sijapp cond.if modules_DEBUGLOG is "true"#
import jimm.DebugLog;
//#sijapp cond.end#


public abstract class Connection implements Runnable
{
	
	// Disconnect flags
	private volatile boolean inputCloseFlag;
	
	// Connection state
	protected volatile boolean state = false;		// true - connected, false - disconnected

	// Receiver thread
	protected volatile Thread rcvThread;
	// Observed by the session watchdog without taking the output or UI locks.
	protected volatile long writeStartedAt;
	private volatile int receivedFrames;

	public final long getWriteStartedAt() { return writeStartedAt; }
	public final int getReceivedFrameCount() { return receivedFrames; }

	// Received packets
	protected Vector rcvdPackets = new Vector(2);
	private int queuedBytes;
	private static final int QUEUE_BYTES = 16 * 1024;

	// Pause before allocating the next frame. One large legacy ICQ frame is
	// allowed by itself; ordinary bridge frames stay within 16 KiB/two items.
	protected final boolean waitForPacketSpace(int length) throws InterruptedException
	{
		synchronized (rcvdPackets)
		{
			while (!getInputCloseFlag() && (rcvdPackets.size() >= 2
					|| (!rcvdPackets.isEmpty() && queuedBytes + length > QUEUE_BYTES)))
				rcvdPackets.wait();
			return !getInputCloseFlag();
		}
	}
	private static int packetBytes(Object packet)
	{
		if (packet instanceof JimmException) return 0;
		return packet instanceof jimm.comm.SnacPacket
				? ((jimm.comm.SnacPacket)packet).getWireLength()
				: ((byte[])packet).length;
	}
	protected final void queuePacket(Object packet)
	{
		synchronized (rcvdPackets)
		{
			if (getInputCloseFlag()) return;
			rcvdPackets.addElement(packet);
			queuedBytes += packetBytes(packet);
			if (!(packet instanceof JimmException)) receivedFrames++;
		}
	}
	protected final void clearPackets()
	{
		synchronized (rcvdPackets)
		{
			rcvdPackets.removeAllElements();
			queuedBytes = 0;
			rcvdPackets.notifyAll();
		}
	}

	// FLAP sequence number
	protected int flapSEQ;

	// Type of connection for exceptions handling
	protected int typeNetwork;
	// Address selected for this login; kept through the auth -> BOS redirect.
	String startupDnsAddress;
	boolean startupDnsFailed;

	// Opens a connection to the specified host and starts the receiver
	// thread
	public synchronized void connect(String hostAndPort)
			throws JimmException
	{

	}
	
	// Returns and updates sequence nr
	public synchronized int getFlapSequence()
	{
		flapSEQ = ++flapSEQ % 0x8000;
		return flapSEQ;
	}

	void setInputCloseFlag(boolean value)
	{
		inputCloseFlag = value;
	}
	
	boolean getInputCloseFlag()
	{
		return inputCloseFlag;
	}

	// Sets the reconnect flag and closes the connection
	final public void notifyToDisconnect()
	{
		setInputCloseFlag(true);
		clearPackets();
	}
	
	public abstract void forceDisconnect();

	// Return the connection state
	public synchronized boolean getState()
	{
		return (this.state);
	}

	// Returns the number of packets available
	public synchronized int available()
	{
		if (this.rcvdPackets == null)
		{
			return (0);
		} else
		{
			return (this.rcvdPackets.size());
		}
	}

	// Returns the next packet, or null if no packet is available
	public Packet getPacket() throws JimmException
	{
		Object packet;
		synchronized (this.rcvdPackets)
		{
			if (this.rcvdPackets.size() == 0)
			{
				return (null);
			}
			packet = this.rcvdPackets.elementAt(0);
			this.rcvdPackets.removeElementAt(0);
			queuedBytes -= packetBytes(packet);
			rcvdPackets.notifyAll();
		}
		// Сокет кладёт SNAC уже разобранным (тело читалось сразу в свой
		// массив); сырой кадр — от других соединений и для семейства 0x15.
		// A terminal read error follows all complete frames from that stream.
		if (packet instanceof JimmException) throw (JimmException)packet;
		if (packet instanceof Packet) return (Packet) packet;
		return (Packet.parse((byte[]) packet));

	}

	// Sends the specified packet always type 5 (FLAP packet)
	public void sendPacket(Packet packet) throws JimmException
	{
	}


	// Main loop
	public void run()
	{

	}

	public boolean haveToSetNullAfterDisconnect()
	{
		return true;
	}
	
	
	/* 23 jan 2009: ICQ patch from Persei */
	
	private static final int sequences[] = {
		5695, 23595, 23620, 23049, 0x2886, 0x2493, 23620, 23049, 2853, 17372, 1255, 
		1796, 1657, 13606, 1930, 23918, 31234, 30120, 0x1BEA, 0x5342, 0x30CC, 
		0x2294, 0x5697, 0x25FA, 0x3303, 0x078A, 0x0FC5, 0x25D6, 
		0x26EE, 0x7570, 0x7F33, 0x4E94, 0x07C9, 0x7339, 0x42A8	
		//	0x39B1, 0x1F07
	};

	protected int getSeqValue()
	{
		Random rand = new Random(System.currentTimeMillis());
		int intRand = rand.nextInt() & 0x7fffffff;
		int res = sequences[intRand % sequences.length]-1;
		//#sijapp cond.if modules_DEBUGLOG is "true"#
		DebugLog.addText ("Flap sequence = " + res);
		//#sijapp cond.end#
		return res;
	}

}

