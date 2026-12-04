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
 File: src/jimm/ContactList.java
 Version: ###VERSION###  Date: ###DATE###
 Author(s): Manuel Linsmayer, Andreas Rossbacher, Artyomov Denis
 *******************************************************************************/

package jimm;

import jimm.Jimm;
import jimm.comm.Message;
import jimm.comm.PlainMessage;
import jimm.comm.SendMessageAction;
import jimm.comm.Util;
import jimm.comm.Icq;
import jimm.util.ResourceBundle;

import java.util.Hashtable;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.util.Enumeration;
import java.util.Random;
import java.util.Vector;
import java.util.Timer;
import java.util.TimerTask;

import javax.microedition.lcdui.*;

import javax.microedition.rms.RecordStore;
import javax.microedition.rms.RecordStoreException;
import javax.microedition.rms.RecordStoreNotFoundException;

//#sijapp cond.if target!="DEFAULT"#
import javax.microedition.media.*;
import javax.microedition.media.control.*;
//#sijapp cond.end#

//#sijapp cond.if target is "RIM"#
//import net.rim.device.api.system.Alert;
//# import net.rim.device.api.system.LED;
//#sijapp cond.end#

import DrawControls.*;
import jimm.Options;
import DrawControls.device.Device;

//////////////////////////////////////////////////////////////////////////////////
public class ContactList implements CommandListener, VirtualTreeCommands,
		JimmScreen
//#sijapp cond.if target!="DEFAULT"#
		, PlayerListener
//#sijapp cond.end#
{
	/* Status (all are mutual exclusive) TODO: move status to ContactItem */
	public static final int STATUS_EVIL = 0x00003000;
	public static final int STATUS_DEPRESSION = 0x00004000;
	public static final int STATUS_HOME = 0x00005000;
	public static final int STATUS_WORK = 0x00006000;
	public static final int STATUS_LUNCH = 0x00002001;
	public static final int STATUS_AWAY = 0x00000001;
	public static final int STATUS_CHAT = 0x00000020;
	public static final int STATUS_DND = 0x00000002;
	public static final int STATUS_INVISIBLE = 0x00000100;
	public static final int STATUS_INVIS_ALL = 0x00000200;
	public static final int STATUS_NA = 0x00000004;
	public static final int STATUS_OCCUPIED = 0x00000010;
	public static final int STATUS_OFFLINE = 0xFFFFFFFF;
	public static final int STATUS_NONE = 0x10000000;
	public static final int STATUS_ONLINE = 0x00000000;

	// In this bridge, invisible means the contact's network is unavailable.
	public static boolean isOnlineStatus(int status)
	{
		return status != STATUS_OFFLINE && status != STATUS_INVISIBLE;
	}

	/* Sound notification typs */
	public static final int SOUND_TYPE_MESSAGE = 1;
	public static final int SOUND_TYPE_TYPING = 3;
	public static final int SOUND_TYPE_DISCONNECT = 4;

	
	private static long lastLoginTime;
	private static boolean needPlayMessNotif = false;
	
//#sijapp cond.if target!="DEFAULT"#
	private static volatile boolean playerFree = true;
	private static long stopTime = StopTimeControl.RESET;
//#sijapp cond.end#	

	private static ContactList _this;


	/** ************************************************************************* */

	/* Version id numbers */
	static private int ssiListLastChangeTime = -1;

	static private int ssiNumberOfItems = 0;

	/* Update help variable */
	private static boolean haveToBeCleared;

	/* Contact items */
	private static Vector cItems;

	/* Group items */
	private static Vector gItems;

	private static boolean treeBuilt = false, treeSorted = false;

	/* Contains tree nodes by groip ids */
	private static Hashtable gNodes = new Hashtable();

	// Промежуточные группы дерева, которых нет в списке с сервера: мост
	// называет группу путём через «/», и каждое звено, кроме последнего,
	// становится своим узлом. Номера у них отрицательные, чтобы не спутать
	// с группами сервера.
	private static Vector synItems = new Vector();

	/* Tree object */
	private static VirtualTree tree;

	private static int onlineCounter;

	/* Constructor */
	public ContactList()
	{
		_this = this;
		try
		{
			load();
		} catch (Exception e)
		{
			haveToBeCleared = false;
			cItems = new Vector();
			invalidateUinIndex();
			gItems = new Vector();
		}
		
//#sijapp cond.if modules_ANTISPAM="true"#		
		antiSpamLoadList();
//#sijapp cond.end#

		tree = new VirtualTree(null, false);
		tree.setVTCommands(this);
		tree.setCyclingCursor(true);

		tree.setFontSize(
			  (JimmUI.statusOnlineImg != null & JimmUI.statusOnlineImg.getHeight() < 16) 
			? VirtualList.SMALL_FONT
			: VirtualList.MEDIUM_FONT);
		tree.setStepSize(0);

		//#sijapp cond.if modules_TRAFFIC is "true" #
		updateTitle(Traffic.getSessionTraffic());
		//#sijapp cond.else #
		//#        updateTitle(0);
		//#sijapp cond.end#

		tree.setCommandListener(this);
	}
	
	/* *********************************************************** */
	final static public int SORT_BY_NAME = 1;
	final static public int SORT_BY_STATUS = 0;
	static private int sortType;

	public int vtCompareNodes(TreeNode node1, TreeNode node2)
	{
		Object obj1 = node1.getData();
		Object obj2 = node2.getData();
		ContactListItem item1 = (ContactListItem) obj1;
		ContactListItem item2 = (ContactListItem) obj2;

		int result = 0;
		switch (sortType)
		{
		case SORT_BY_NAME:
			result = item1.getSortText().compareTo(item2.getSortText());
			break;
		case SORT_BY_STATUS:
			int weight1 = item1.getSortWeight();
			int weight2 = item2.getSortWeight();
			if (weight1 == weight2)
				result = item1.getSortText().compareTo(item2.getSortText());
			else
				result = (weight1 < weight2) ? -1 : 1;
			break;
		}

		return result;
	}

	/* *********************************************************** */
	
	static void resetLoginTimer()
	{
		lastLoginTime = System.currentTimeMillis();
	}

	// TeleMotoMax: одна мелодия (и одна вибрация) на пачку сообщений.
	// После входа мост отдаёт накопившееся, и каждое сообщение звенело
	// отдельно; в обычное время подряд идущие сообщения тоже сливаются.
	private static long lastMessageAlert;
	static boolean lastAlertAllowed;
	private static final long LOGIN_BURST_MS = 20 * 1000;   // после входа — один раз
	private static final long ALERT_GAP_MS = 2 * 1000;      // обычно — не чаще раза в 2 с

	private static boolean messageAlertGate()
	{
		long now = System.currentTimeMillis();
		long gap = (now - lastLoginTime < LOGIN_BURST_MS) ? LOGIN_BURST_MS : ALERT_GAP_MS;
		if (now - lastMessageAlert < gap) return false;
		lastMessageAlert = now;
		return true;
	}
	
	/* Returns reference to tree */
	static public VirtualList getVisibleContactListRef()
	{
		return tree;
	}

	/* Returns the id number #1 which identifies (together with id number #2)
	 the saved contact list version */
	static public int getSsiListLastChangeTime()
	{
		return ssiListLastChangeTime;
	}

	/* Returns the id number #2 which identifies (together with id number #1)
	 the saved contact list version */
	static public int getSsiNumberOfItems()
	{
		return (ssiNumberOfItems);
	}

	// Returns number of contact items
	static public int getSize()
	{
		return cItems.size();
	}

	static private ContactItem getCItem(int index)
	{
		return (ContactItem) cItems.elementAt(index);
	}

	// Returns all contact items as array
	static public synchronized ContactItem[] getContactItems()
	{
		ContactItem[] cItems_ = new ContactItem[cItems
				.size()];
		ContactList.cItems.copyInto(cItems_);
		return (cItems_);
	}

	// Returns all group items as array
	static public ContactListGroupItem[] getGroupItems()
	{
		synchronized (_this)
		{
			ContactListGroupItem[] gItems_ = new ContactListGroupItem[gItems.size()];
			ContactList.gItems.copyInto(gItems_);
			return (gItems_);
		}
	}
	
	static public void showStatusInCaption(int status)
	{
		StatusInfo statInfo = JimmUI.findStatus(StatusInfo.TYPE_STATUS, status == -1 ? Icq.getCurrentStatus() : status);
		tree.setCapImage(new Image[] {statInfo != null ? statInfo.getImage() : null});
	}
	
	public void activate()
	{
		ContactList.activateList();
	}
	
	public boolean isScreenActive()
	{
		return tree.isActive();
	}
	
	// Request display of the given alert and the main menu afterwards
	static public void activateList(Alert alert)
	{
		ContactList.tree.activate(Jimm.display, alert);
	}

	// Request display of the main menu
	static public void activateList()
	{

		showStatusInCaption(-1);
		
		//#sijapp cond.if modules_TRAFFIC is "true" #
		updateTitle(Traffic.getSessionTraffic());
		//#sijapp cond.else #
		updateTitle(0);
		//#sijapp cond.end#
		
		// show contact list
		tree.lock();
		buildTree();
		sortAll();
		tree.unlock();
		
		JimmUI.setColorScheme(tree, true, -1, true);
		tree.removeAllCommands();
		
		tree.addCommandEx(JimmUI.cmdSelect, VirtualList.MENU_TYPE_RIGHT_BAR);
		tree.addCommandEx(JimmUI.cmdMenu, VirtualList.MENU_TYPE_LEFT_BAR);
		
		ContactList.tree.activate(Jimm.display);
		JimmUI.setLastScreen(_this, true);

		//#sijapp cond.if target isnot "DEFAULT" #
		if (needPlayMessNotif)
		{
			needPlayMessNotif = false;
			playSoundNotification(SOUND_TYPE_MESSAGE);
		}
		//#sijapp cond.end#		
	}

	// is called by options form when options changed
	static public void optionsChanged(boolean needToRebuildTree,
			boolean needToSortContacts)
	{
		if (needToRebuildTree) treeBuilt = false;
		if (needToSortContacts) treeSorted = false;
	}

	// Tries to load contact list from record store
	static private void load() throws Exception, IOException, RecordStoreException
	{
		// Initialize vectors
		ContactList.cItems = new Vector();
		invalidateUinIndex();
		ContactList.gItems = new Vector();

		// Check whether record store exists
		String[] recordStores = RecordStore.listRecordStores();
		boolean exist = false;
		for (int i = 0; i < recordStores.length; i++)
		{
			if (recordStores[i].equals("contactlist"))
			{
				exist = true;
				break;
			}
		}
		if (!exist)
			throw (new Exception());

		// Open record store
		RecordStore cl = RecordStore.openRecordStore("contactlist", false);

		try
		{
			// Temporary variables
			byte[] buf;
			ByteArrayInputStream bais;
			DataInputStream dis;

			// Get version info from record store
			buf = cl.getRecord(1);
			bais = new ByteArrayInputStream(buf);
			dis = new DataInputStream(bais);
			if (!(dis.readUTF().equals(Jimm.VERSION)))
				throw (new IOException());

			// Get version ids from the record store
			buf = cl.getRecord(2);
			bais = new ByteArrayInputStream(buf);
			dis = new DataInputStream(bais);
			ssiListLastChangeTime = dis.readInt();
			ssiNumberOfItems = dis.readUnsignedShort();

			// Read all remaining items from the record store
			int marker = 3;

			//#sijapp cond.if modules_DEBUGLOG is "true"#
			System.gc();
			long mem = Runtime.getRuntime().freeMemory();
			//#sijapp cond.end#

			byte type;
			while (marker <= cl.getNumRecords())
			{

				// Get type of the next item
				buf = cl.getRecord(marker++);
				bais = new ByteArrayInputStream(buf);
				dis = new DataInputStream(bais);

				// Loop until no more items are available
				//int load = 0;
				while (dis.available() > 0)
				{
					// Get item type
					type = dis.readByte();

					// Normal contact
					if (type == 0)
					{
						// Instantiate ContactItem object and add to vector
						ContactItem ci = new ContactItem();
						ci.loadFromStream(dis);
						ContactList.cItems.addElement(ci);
						invalidateUinIndex();
					}
					// Group of contacts
					else if (type == 1)
					{
						// Instantiate ContactListGroupItem object and add to vector
						ContactListGroupItem gi = new ContactListGroupItem();
						gi.loadFromStream(dis);
						ContactList.gItems.addElement(gi);
					}
				}
			}

			//#sijapp cond.if modules_DEBUGLOG is "true"#
			buf = null;
			dis = null;
			bais = null;
			System.gc();
			System.out.println("\n clload mem used: "
					+ (mem - Runtime.getRuntime().freeMemory()));
			//#sijapp cond.end#
		} finally
		{
			// Close record store
			cl.closeRecordStore();
		}
	}

	// Save contact list to record store
	static protected void save() throws IOException, RecordStoreException
	{
		// Try to delete the record store
		try
		{
			RecordStore.deleteRecordStore("contactlist");
		} catch (RecordStoreNotFoundException e)
		{
			// Do nothing
		}

		// Create new record store
		RecordStore cl = RecordStore.openRecordStore("contactlist", true);

		// Temporary variables
		ByteArrayOutputStream baos;
		DataOutputStream dos;
		byte[] buf;

		// Add version info to record store
		baos = new ByteArrayOutputStream();
		dos = new DataOutputStream(baos);
		dos.writeUTF(Jimm.VERSION);
		buf = baos.toByteArray();
		cl.addRecord(buf, 0, buf.length);

		// Add version ids to the record store
		baos.reset();
		dos.writeInt(ssiListLastChangeTime);
		dos.writeShort((short) ssiNumberOfItems);
		buf = baos.toByteArray();
		cl.addRecord(buf, 0, buf.length);

		// Initialize buffer
		baos.reset();

		// Iterate through all contact items
		int cItemsCount = cItems.size();
		int totalCount = cItemsCount + gItems.size();
		ContactItem cItem;
		ContactListGroupItem gItem;
		for (int i = 0; i < totalCount; i++)
		{
			if (i < cItemsCount)
			{
				cItem = getCItem(i);
				cItem.saveToStream(dos);
			}
			else
			{
				gItem = (ContactListGroupItem) gItems
						.elementAt(i - cItemsCount);
				gItem.saveToStream(dos);
			}

			// Start new record if it exceeds 4000 bytes
			if ((baos.size() >= 4000) || (i == totalCount - 1))
			{
				// Save record
				buf = baos.toByteArray();
				cl.addRecord(buf, 0, buf.length);

				// Initialize buffer
				baos.reset();
			}
		}
		cItem = null;
		gItem = null;

		// Close record store
		cl.closeRecordStore();
	}
	
	// called before jimm start to connect to server
	// TeleMotoMax: сервер ответил «список не менялся» — контакты остаются
	// те, что в памяти (или загружены из записи телефона при старте). Полный
	// список по приходу помечает контакты с открытыми чатами и сбрасывает
	// дерево; здесь то же самое, иначе после переподключения жирные имена
	// чатов пропадали бы до следующего сообщения.
	static public void rosterUnchanged()
	{
		synchronized (_this)
		{
			for (int i = getSize() - 1; i >= 0; i--)
			{
				ContactItem cItem = getCItem(i);
				cItem.setBooleanValue(ContactItem.CONTACTITEM_HAS_CHAT,
						ChatHistory.chatHistoryExists(cItem.getStringValue(ContactItem.CONTACTITEM_UIN)));
				ChatHistory.updateChatIfExists(cItem);
			}
			haveToBeCleared = false;
			treeBuilt = false;
		}
	}

	public static void beforeConnect()
	{
		treeBuilt = treeSorted = false;
		haveToBeCleared = true;
		tree.clear();
		setStatusesOffline();
	}

	static public void setStatusesOffline()
	{
		onlineCounter = 0;
		for (int i = cItems.size() - 1; i >= 0; i--)
		{
			ContactItem item = getCItem(i);
			item.setIntValue(ContactItem.CONTACTITEM_STATUS, ContactList.STATUS_OFFLINE);
		}
		for (int i = gItems.size() - 1; i >= 0; i--)
			((ContactListGroupItem) gItems.elementAt(i)).setCounters(0, 0);
	}

	// Updates the client-side contact list (called when a new roster has been
	// received)
	static public void update(int versionId1_, int versionId2_, ContactListItem[] items, Vector privData)
	{
		synchronized (_this)
		{
			// Remove all Elemente form the old ContactList
			if (haveToBeCleared)
			{
				cItems.removeAllElements();
				invalidateUinIndex();
				gItems.removeAllElements();
				haveToBeCleared = false;
				ssiNumberOfItems = 0;
			}

			// Add new contact items and group items
			for (int i = 0; i < items.length; i++)
			{
				if (items[i] instanceof ContactItem)
				{
					cItems.addElement(items[i]);
					invalidateUinIndex();
				} else if (items[i] instanceof ContactListGroupItem)
				{
					gItems.addElement(items[i]);
				}
			}
			ssiNumberOfItems += versionId2_;
			
			// Privacy data
			if (privData != null && !privData.isEmpty())
			{
				Hashtable list = new Hashtable();
				
				for (int i = cItems.size()-1; i >= 0; i--) 
					list.put(((ContactItem)cItems.elementAt(i)).getStringValue(ContactItem.CONTACTITEM_UIN), cItems.elementAt(i));
				
				int size = privData.size();
				String uin;
				int[] data;
				ContactItem ci;
				for (int i = 0; i < size; i += 2)
				{
					uin = (String)privData.elementAt(i);
					data = (int[]) privData.elementAt(i+1);
					
					ci = (ContactItem)list.get(uin);
					if (ci == null) continue;

					ci.setIntValue(data[0], data[1]);
				}
				ci = null;
			}

			// Save new contact list
			if (versionId1_ != 0)
			{
				ssiListLastChangeTime = versionId1_;
				safeSave();
				treeBuilt = false;

				ContactItem cItem;
				// Which contacts already have chats?
				for (int i = getSize() - 1; i >= 0; i--)
				{
					cItem = getCItem(i);
					cItem.setBooleanValue
					(
						ContactItem.CONTACTITEM_HAS_CHAT,
						ChatHistory.chatHistoryExists(cItem.getStringValue(ContactItem.CONTACTITEM_UIN))
					);
					ChatHistory.updateChatIfExists(cItem);
				}
				cItem = null;
			}
		}
	}

	public static void safeSave()
	{
		try
		{
			save();
		} catch (Exception e)
		{
		}
	}

	//==================================//
	//                                  //
	//    WORKING WITH CONTACTS TREE    //
	//                                  //  
	//==================================//

	// Sorts the contacts and calc online counters
	static private void sortAll()
	{
		if (treeSorted) return;
		sortType = Options.getInt(Options.OPTION_CL_SORT_BY);
		if (Options.getBoolean(Options.OPTION_USE_GROUPS))
		{
			
			// Sort groups
			tree.sortNode(null);
			
			// Sort contacts
			ContactListGroupItem gItem;
			TreeNode groupNode;
			for (int i = 0; i < gItems.size(); i++)
			{
				gItem = (ContactListGroupItem) gItems.elementAt(i);
				groupNode = (TreeNode) gNodes.get(new Integer(gItem.getId()));
				tree.sortNode(groupNode);
				calcGroupData(groupNode, gItem);
			}
			// Промежуточные группы — тоже: их содержимое это вложенные группы,
			// а счётчики складываются из всего, что внутри.
			for (int i = 0; i < synItems.size(); i++)
			{
				gItem = (ContactListGroupItem) synItems.elementAt(i);
				groupNode = (TreeNode) gNodes.get(new Integer(gItem.getId()));
				if (groupNode == null) continue;
				tree.sortNode(groupNode);
				calcGroupData(groupNode, gItem);
			}
			gItem = null;
			groupNode = null;
		} else
			tree.sortNode(null);
		treeSorted = true;
	}
	
	static private TreeNode addGroupNodeInternal(ContactListGroupItem item)
	{
		TreeNode groupNode = tree.addNode(null, item);
		gNodes.put(new Integer(item.getId()), groupNode);
		return groupNode;
	}

	// Глубже этого вложенность не разбираем: остаток пути остаётся в имени.
	private static final int MAX_GROUP_DEPTH = 4;

	static private int countSlashes(String path)
	{
		int n = 0;
		for (int i = 0; i < path.length(); i++) if (path.charAt(i) == '/') n++;
		return n > MAX_GROUP_DEPTH ? MAX_GROUP_DEPTH : n;
	}

	// Узел для пути родителя: существующая группа с таким полным именем или
	// промежуточный узел, который заводится по дороге вместе со всеми
	// недостающими предками.
	static private TreeNode parentNodeFor(String path, Hashtable byPath)
	{
		TreeNode node = (TreeNode) byPath.get(path);
		if (node != null) return node;
		int cut = path.lastIndexOf('/');
		TreeNode parent = (cut < 0) ? null : parentNodeFor(path.substring(0, cut), byPath);
		ContactListGroupItem syn = new ContactListGroupItem(-(synItems.size() + 1), path);
		syn.setParent(parent == null ? null : (ContactListGroupItem) parent.getData());
		syn.setLabel(cut < 0 ? path : path.substring(cut + 1));
		synItems.addElement(syn);
		node = tree.addNode(parent, syn);
		gNodes.put(new Integer(syn.getId()), node);
		byPath.put(path, node);
		return node;
	}

	// Builds contacts tree (without sorting) 
	static private void buildTree()
	{
		int i, gCount, cCount;
		boolean use_groups = Options.getBoolean(Options.OPTION_USE_GROUPS);
		boolean only_online = Options.getBoolean(Options.OPTION_CL_HIDE_OFFLINE);

		cCount = cItems.size();
		gCount = gItems.size();
		if (treeBuilt || ((cCount == 0) && (gCount == 0))) return;

		tree.clear();
		tree.setShowButtons(use_groups);

		// add group nodes
		gNodes.clear();

		if (use_groups)
		{
			synItems.removeAllElements();
			Hashtable byPath = new Hashtable();      // полный путь -> TreeNode
			// Сначала короткие пути: родительская группа должна быть в дереве
			// раньше дочерней, иначе под неё заведётся лишний узел.
			for (int depth = 0; depth <= MAX_GROUP_DEPTH; depth++)
			{
				for (i = 0; i < gCount; i++)
				{
					ContactListGroupItem item = (ContactListGroupItem) gItems.elementAt(i);
					String path = item.getName();
					if (countSlashes(path) != depth) continue;
					int cut = path.lastIndexOf('/');
					TreeNode parent = (cut < 0) ? null : parentNodeFor(path.substring(0, cut), byPath);
					item.setParent(parent == null ? null : (ContactListGroupItem) parent.getData());
					item.setLabel(cut < 0 ? path : path.substring(cut + 1));
					TreeNode node = tree.addNode(parent, item);
					gNodes.put(new Integer(item.getId()), node);
					byPath.put(path, node);
				}
			}
			byPath = null;
		}

		// add contacts
		ContactItem cItem;
		for (i = 0; i < cCount; i++)
		{
			cItem = getCItem(i);

			if (only_online
					&& !isOnlineStatus(cItem.getIntValue(ContactItem.CONTACTITEM_STATUS))
					&& !cItem.mustBeShownAnyWay())
				continue;

			if (use_groups)
			{
				int group = cItem.getIntValue(ContactItem.CONTACTITEM_GROUP);
				TreeNode groupNode = (TreeNode) gNodes.get(new Integer(group));
				tree.addNode(groupNode, cItem);
			} else
			{
				tree.addNode(null, cItem);
			}
		}
		cItem = null;
		
		// Delete empty groups
		if (Options.getBoolean(Options.OPTION_CL_HIDE_EMPTY) && use_groups)
			for (i = gItems.size()-1; i >= 0; i--)
			{
				ContactListGroupItem gItem = (ContactListGroupItem) gItems.elementAt(i);
				Integer intGroup = new Integer(gItem.getId());
				TreeNode groupNode = (TreeNode) gNodes.get(intGroup);
				if (groupNode.size() == 0)
				{
					tree.removeNode(groupNode);
					gNodes.remove(intGroup);
				}
			}
		// Промежуточные узлы, оставшиеся без содержимого, — тоже лишние.
		if (Options.getBoolean(Options.OPTION_CL_HIDE_EMPTY) && use_groups)
			for (i = synItems.size() - 1; i >= 0; i--)
			{
				ContactListGroupItem syn = (ContactListGroupItem) synItems.elementAt(i);
				Integer key = new Integer(syn.getId());
				TreeNode node = (TreeNode) gNodes.get(key);
				if (node != null && node.size() == 0)
				{
					tree.removeNode(node);
					gNodes.remove(key);
				}
			}

		treeSorted = false;
		treeBuilt = true;
	}

	// Returns reference to group with id or null if group not found
	public static ContactListGroupItem getGroupById(int id)
	{
		ContactListGroupItem group;
		for (int i = gItems.size() - 1; i >= 0; i--)
		{
			group = (ContactListGroupItem) gItems.elementAt(i);
			if (group.getId() == id) return group;
		}
		group = null;
		return null;
	}

	private static volatile ContactItem[] uinIndex;
	private static Vector indexedItems;

	private static void invalidateUinIndex() { indexedItems = null; uinIndex = null; }

	// One pointer per contact, sorted without changing roster/tree order.
	// Unlike a Hashtable this has no entries, boxed keys or spare buckets.
	static public ContactItem getItembyUIN(String uin)
	{
		try { return getItembyUIN(Integer.parseInt(uin)); }
		catch (NumberFormatException invalid) { return null; }
	}

	static public ContactItem getItembyUIN(int number)
	{
		Vector source = cItems;
		synchronized (source)
		{
			ContactItem[] index = uinIndex;
			if (index == null || indexedItems != source || index.length != source.size())
			{
				try
				{
					index = new ContactItem[source.size()];
					source.copyInto(index);
					for (int i = 1; i < index.length; i++)
					{
						ContactItem item = index[i];
						int at = i;
						while (at > 0 && index[at - 1].getUIN() > item.getUIN())
						{ index[at] = index[at - 1]; at--; }
						index[at] = item;
					}
					indexedItems = source;
					uinIndex = index;
				}
				catch (OutOfMemoryError lowHeap)
				{
					for (int i = source.size() - 1; i >= 0; i--)
					{
						ContactItem item = (ContactItem)source.elementAt(i);
						if (item.getUIN() == number) return item;
					}
					return null;
				}
			}
			int low = 0, high = index.length;
			while (low < high)
			{
				int mid = (low + high) / 2;
				if (index[mid].getUIN() <= number) low = mid + 1;
				else high = mid;
			}
			return low > 0 && index[low - 1].getUIN() == number ? index[low - 1] : null;
		}
	}

	static public ContactItem[] getGroupItems(int groupId)
	{
		Vector vect = new Vector();
		ContactItem cItem;
		for (int i = 0; i < cItems.size(); i++)
		{
			cItem = getCItem(i);
			if (cItem.getIntValue(ContactItem.CONTACTITEM_GROUP) == groupId)
				vect.addElement(cItem);
		}
		cItem = null;

		ContactItem[] result = new ContactItem[vect
				.size()];
		vect.copyInto(result);

		return result;
	}

	// Calculates online/total values for group
	static private void calcGroupData(TreeNode groupNode,
			ContactListGroupItem group)
	{
		if ((group == null) || (groupNode == null))
			return;

		int[] counts = new int[2];          // в сети, всего — по всему поддереву
		countNode(groupNode, counts);
		group.setCounters(counts[0], counts[1]);
	}

	// Контакты узла вместе с вложенными группами: у группы-пути счётчик
	// складывается из всего, что под ней.
	static private void countNode(TreeNode node, int[] counts)
	{
		int size = node.size();
		for (int i = 0; i < size; i++)
		{
			TreeNode child = node.elementAt(i);
			Object data = child.getData();
			if (data instanceof ContactItem)
			{
				counts[1]++;
				if (isOnlineStatus(((ContactItem) data).getIntValue(ContactItem.CONTACTITEM_STATUS)))
					counts[0]++;
			}
			else countNode(child, counts);
		}
	}

	private static int presenceDepth;
	private static final Vector presenceGroups = new Vector(2);
	private static TreeNode presenceCurrent;
	private static boolean presenceCaption;

	private static void sortAfterPresence(TreeNode group)
	{
		if (!presenceGroups.contains(group)) presenceGroups.addElement(group);
	}

	// A presence packet can contain many contacts. Keep the existing nodes
	// and cursor, sort each affected group once, then rebuild/paint once.
	public static void beginPresenceUpdates()
	{
		if (presenceDepth++ != 0) return;
		sortType = Options.getInt(Options.OPTION_CL_SORT_BY);
		presenceCurrent = tree.getCurrentItem();
		presenceCaption = false;
		tree.lock();
	}

	public static void endPresenceUpdates()
	{
		if (--presenceDepth != 0) return;
		try
		{
			for (int i = 0; i < presenceGroups.size(); i++)
				tree.sortNode((TreeNode)presenceGroups.elementAt(i));
			if (presenceCaption)
			{
				//#sijapp cond.if modules_TRAFFIC="true"#
				updateTitle(Traffic.getSessionTraffic());
				//#sijapp cond.else#
				//# updateTitle(0);
				//#sijapp cond.end#
			}
			tree.setCurrentItem(presenceCurrent);
		}
		finally
		{
			presenceGroups.removeAllElements();
			presenceCurrent = null;
			tree.unlock();
		}
	}

	// Must be called after any changes in contacts
	public static void contactChanged(ContactItem item,
			boolean setCurrent, boolean needSorting)
	{
		if (!treeBuilt)
			return;

		boolean contactExistInTree = false, contactExistsInList, wasDeleted = false, haveToAdd = false, haveToDelete = false;
		TreeNode cItemNode = null;
		int i, count, groupId;

		int status = item.getIntValue(ContactItem.CONTACTITEM_STATUS);

		int uin = item.getUIN();

		// which group id ?
		groupId = item.getIntValue(ContactItem.CONTACTITEM_GROUP);

		boolean only_online = Options.getBoolean(Options.OPTION_CL_HIDE_OFFLINE);
		boolean showGroups = Options.getBoolean(Options.OPTION_USE_GROUPS);
		boolean only_not_empty = Options.getBoolean(Options.OPTION_CL_HIDE_EMPTY);

		// Whitch group node?
		TreeNode groupNode = (TreeNode) gNodes.get(new Integer(groupId));
		if (groupNode == null) groupNode = tree.getRoot();

		// Does contact exists in tree?
		count = groupNode.size();
		Object data;
		for (i = 0; i < count; i++)
		{
			cItemNode = groupNode.elementAt(i);
			data = cItemNode.getData();
			if (!(data instanceof ContactItem))
				continue;
			if (((ContactItem) data).getUIN() != uin)
				continue;
			contactExistInTree = true;
			break;
		}
		data = null;

		// Presence records already used the UIN index. Other callers also
		// pass removed items and contacts sharing a UIN during roster edits.
		contactExistsInList = (presenceDepth != 0 && getItembyUIN(uin) == item)
				|| cItems.indexOf(item) != -1;

		// Lock tree repainting
		if (presenceDepth == 0) tree.lock();

		haveToAdd = contactExistsInList && !contactExistInTree;
		if (only_online)
			haveToAdd &= isOnlineStatus(status) || item.mustBeShownAnyWay();

		haveToDelete = !contactExistsInList && contactExistInTree;
		if (only_online && contactExistInTree)
			haveToDelete |= (!isOnlineStatus(status) && !item
					.mustBeShownAnyWay());

		// if have to add new contact
		if (haveToAdd)
		{
			if (only_not_empty && showGroups && !gNodes.containsKey(new Integer(groupId)))
			{
				ContactListGroupItem group = getGroupById(groupId);
				groupNode = (group != null) ? addGroupNodeInternal(group) : tree.getRoot();
			}
			cItemNode = tree.addNode(groupNode, item);
		}

		// if have to delete contact
		else if (haveToDelete)
		{
			tree.removeNode(cItemNode);
			if (only_not_empty && showGroups)
			{
				if (groupNode.size() == 0)
				{
					tree.removeNode(groupNode);
					gNodes.remove(new Integer(groupId));
				}
			}
			wasDeleted = true;
		}

		// sort group
		boolean visibleNode = !wasDeleted && (contactExistInTree || haveToAdd);
		if ((needSorting || haveToAdd) && visibleNode && presenceDepth != 0)
		{
			sortAfterPresence(groupNode);
		}
		else if (needSorting && visibleNode)
		{
			boolean isCurrent = (tree.getCurrentItem() == cItemNode), inserted = false;

			tree.deleteChild(groupNode, tree.getIndexOfChild(groupNode,
					cItemNode));

			int contCount = groupNode.size();
			sortType = Options.getInt(Options.OPTION_CL_SORT_BY);

			// TODO: Make binary search instead of linear before child insertion!!!
			TreeNode testNode;
			for (int j = 0; j < contCount; j++)
			{
				testNode = groupNode.elementAt(j);
				if (!(testNode.getData() instanceof ContactItem))
					continue;
				if (_this.vtCompareNodes(cItemNode, testNode) < 0)
				{
					tree.insertChild(groupNode, cItemNode, j);
					inserted = true;
					break;
				}
			}
			testNode = null;
			if (!inserted)
				tree.insertChild(groupNode, cItemNode, contCount);
			if (isCurrent)
				tree.setCurrentItem(cItemNode);
		}

		// if set current
		if (setCurrent && visibleNode)
			tree.setCurrentItem(cItemNode);

		// unlock tree and repaint
		if (presenceDepth == 0) tree.unlock();

		// change status for chat (if exists)
		item.setStatusImage();
	}

	/* lastUnknownStatus is used for adding contact item as sometimes online messages
	 is received before contact is added to internal list */
	private static int lastUnknownStatus = STATUS_NONE;

	// Updates the client-side contact list (called when a contact changes status)
	// DO NOT CALL THIS DIRECTLY FROM OTHER THREAND THAN MAIN!
	// USE RunnableImpl.updateContactList INSTEAD!
	static public synchronized void update(String uin, int status,
			byte[] internalIP, byte[] externalIP, int dcPort, int dcType,
			int icqProt, int authCookie, int signon, int online, int idle, int regdate
			//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
			, byte[] biHash
			//#sijapp cond.end#
	)
	{
		updatePresence(getItembyUIN(uin), status, signon, online, idle, regdate
			//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
			, biHash
			//#sijapp cond.end#
		);
	}

	static public synchronized void updatePresence(ContactItem cItem, int status,
			int signon, int online, int idle, int regdate
			//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
			, byte[] biHash
			//#sijapp cond.end#
	)
	{
		int trueStatus = Util.translateStatusReceived(status);

		if (cItem == null)
		{
			lastUnknownStatus = trueStatus;
			return;
		}

		int oldStatus = cItem.getIntValue(ContactItem.CONTACTITEM_STATUS);
		int oldWeight = cItem.getSortWeight();

		boolean statusChanged = (oldStatus != trueStatus);
		boolean wasOnline = isOnlineStatus(oldStatus);
		boolean nowOnline = isOnlineStatus(trueStatus);

		if (!nowOnline)
		{
			//#sijapp cond.if target isnot "DEFAULT"#
			cItem.BeginTyping(false);
			//#sijapp cond.end#
		}

		// Online counters
		statusChanged(cItem, wasOnline, nowOnline, 0);

		// Set Status
		cItem.setIntValue(ContactItem.CONTACTITEM_STATUS, trueStatus);
		
		//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
		// Bridge build: the short update(uin, status) used for "user offline"
		// passes null here and wiped the icon hash, so the card of an offline
		// contact never asked for the avatar. Keep the last hash until the
		// server sends a new one.
		if (biHash != null)
			cItem.setBytesArray(ContactItem.CONTACTITEM_BUDDYICON_HASH, biHash);
		//#sijapp cond.end#

		// Update DC values

		// Update time values
		cItem.setIntValue(ContactItem.CONTACTITEM_SIGNON, signon);
		cItem.setIntValue(ContactItem.CONTACTITEM_ONLINE, online);
		cItem.setIntValue(ContactItem.CONTACTITEM_IDLE, idle);
		cItem.setIntValue(ContactItem.CONTACTITEM_REG, regdate);

		// Update visual list
		if (statusChanged && treeBuilt)
		{
			boolean orderChanged = (presenceDepth == 0 || sortType == SORT_BY_STATUS)
					&& oldWeight != cItem.getSortWeight();
			// A regular roster contact keeps its node when the filter shows
			// both states. Its row draws directly from cItem after unlock.
			if (presenceDepth != 0 && !cItem.getBooleanValue(ContactItem.CONTACTITEM_IS_TEMP)
					&& (!Options.getBoolean(Options.OPTION_CL_HIDE_OFFLINE) || (wasOnline && nowOnline)))
			{
				if (orderChanged)
				{
					TreeNode group = null;
					if (Options.getBoolean(Options.OPTION_USE_GROUPS))
						group = (TreeNode)gNodes.get(new Integer(cItem.getIntValue(ContactItem.CONTACTITEM_GROUP)));
					sortAfterPresence(group == null ? tree.getRoot() : group);
				}
				cItem.setStatusImage();
			}
			else contactChanged(cItem, false, orderChanged);
		}
		
		if (tree.isActive() && presenceDepth == 0)
		{
			Object curScr = JimmUI.getCurrentScreen();
			String text = null;
			if (oldStatus != trueStatus && trueStatus != STATUS_ONLINE)
			{
				StatusInfo statInfo = JimmUI.findStatus(StatusInfo.TYPE_STATUS, trueStatus);
				text = (statInfo != null) ? statInfo.getText() : null;
			}
			
			if (text != null) JimmUI.showCapText(curScr, cItem.getStringValue(ContactItem.CONTACTITEM_NAME)+": "+text, TimerTasks.TYPE_FLASH);
		}
	}

	// Updates the client-side contact list (called when a contact changes status)
	static public synchronized void update(String uin, int status)
	{
		update(uin, status, null, null, 0, 0, -1, 0, -1, -1, -1, -1
		//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
		, null
		//#sijapp cond.end#
			);
	}

	//#sijapp cond.if target!="DEFAULT" & modules_AVATARS="true"#
	static public synchronized void update(String uin, Image image, byte[] biHashOfDone)
	{
		ContactItem cItem = getItembyUIN(uin);

		if (cItem == null)
		{
			return;
		}

		cItem.setImage(ContactItem.CONTACTITEM_BUDDYICON, image);
		cItem.setBytesArray(ContactItem.CONTACTITEM_BUDDYICON_HASH_READY, biHashOfDone);

		// TeleMotoMax: a decoded avatar costs width*height*4 bytes of heap
		// (160x160 is ~100 KB) and Jimm kept every one until re-login.
		// Keep only the latest one, and drop even that after a while; the
		// contact forgets the "got it" mark, so opening the card again
		// simply re-requests the picture.
		iconOwners.removeElement(uin);
		iconOwners.addElement(uin);
		dropIcons(MAX_ICONS);
		if (iconDropTask != null) iconDropTask.cancel();
		iconDropTask = new TimerTask() {
			public void run() { try { dropIcons(0); } catch (Throwable ignore) {} }
		};
		Jimm.getTimerRef().schedule(iconDropTask, ICON_TTL_MS);
	}
	private static final int MAX_ICONS = 1;
	private static final long ICON_TTL_MS = 30 * 1000L;
	private static final Vector iconOwners = new Vector();
	private static TimerTask iconDropTask;

	// Photos need the decoded bitmap space more than this disposable cache.
	static public synchronized void releaseAvatars()
	{
		if (iconDropTask != null) iconDropTask.cancel();
		iconDropTask = null;
		dropIcons(0);
		JimmUI.releaseUserInfoAvatar(null);
	}

	// Drops avatars until at most `keep` remain in memory (oldest first).
	static private synchronized void dropIcons(int keep)
	{
		while (iconOwners.size() > keep)
		{
			String old = (String) iconOwners.elementAt(0);
			iconOwners.removeElementAt(0);
			// The card's TextList holds a separate reference to this bitmap.
			JimmUI.releaseUserInfoAvatar(old);
			ContactItem victim = getItembyUIN(old);
			if (victim == null) continue;
			victim.setImage(ContactItem.CONTACTITEM_BUDDYICON, null);
			victim.setBytesArray(ContactItem.CONTACTITEM_BUDDYICON_HASH_READY, null);
		}
	}
	//#sijapp cond.end#

	static private void statusChanged(ContactItem cItem,
			boolean wasOnline, boolean nowOnline, int totalChange)
	{
		if (wasOnline == nowOnline && totalChange == 0) return;
		int onlineChange = (nowOnline ? 1 : 0) - (wasOnline ? 1 : 0);
		onlineCounter += onlineChange;
		ContactListGroupItem group = getGroupById(cItem.getIntValue(ContactItem.CONTACTITEM_GROUP));
		if (group != null) group.updateCounters(onlineChange, totalChange);
		if (presenceDepth != 0) presenceCaption = true;
		else MainThread.updateContactListCaption();
	}

	//Updates the title of the list
	static public void updateTitle(int traffic)
	{
		String text = onlineCounter + "/" + cItems.size();
		if (traffic != 0) text += " " + traffic + ResourceBundle.getString("kb");
		//#sijapp cond.if target is "SIEMENS2"#
		//#		if( Options.getBoolean(Options.OPTION_FULL_SCREEN) )
		//#		{
		//#			String accuLevel = System.getProperty("MPJC_CAP");
		//#			if( accuLevel != null )
		//#				text += " " + accuLevel + "%";
		//#		}
		//#sijapp cond.end#
		tree.setCaption(text);
	}

	// Removes a contact list item
	static public void removeContactItem(ContactItem cItem)
	{
		synchronized (_this)
		{
			// Remove given contact item
			ContactList.cItems.removeElement(cItem);
			invalidateUinIndex();

			// Update visual list
			contactChanged(cItem, false, false);

			// Update online counters
			statusChanged(
					cItem,
					isOnlineStatus(cItem.getIntValue(ContactItem.CONTACTITEM_STATUS)),
					false, -1);

			// Save list
			safeSave();
		}
	}

	// Adds a contact list item
	static public void addContactItem(ContactItem cItem)
	{
		synchronized (_this)
		{
			if (!cItem.getBooleanValue(ContactItem.CONTACTITEM_ADDED))
			{
				// does contact already exists or temporary ?
				ContactItem oldItem = getItembyUIN(cItem
						.getStringValue(ContactItem.CONTACTITEM_UIN));
				if (oldItem != null)
				{
					removeContactItem(oldItem);
					lastUnknownStatus = oldItem
							.getIntValue(ContactItem.CONTACTITEM_STATUS);
				}

				// Add given contact item
				cItems.addElement(cItem);
				invalidateUinIndex();
				cItem.setBooleanValue(ContactItem.CONTACTITEM_ADDED,
						true);

				// Check is chat availible 
				cItem
						.setBooleanValue(
								ContactItem.CONTACTITEM_HAS_CHAT,
								ChatHistory
										.chatHistoryExists(cItem
												.getStringValue(ContactItem.CONTACTITEM_UIN)));

				// Set contact status (if already received)
				if (lastUnknownStatus != STATUS_NONE)
				{
					cItem.setIntValue(ContactItem.CONTACTITEM_STATUS,
							lastUnknownStatus);
					lastUnknownStatus = STATUS_NONE;
				}

				// Update visual list
				contactChanged(cItem, true, true);

				// Update online counters
				statusChanged(
						cItem,
						false,
						isOnlineStatus(cItem.getIntValue(ContactItem.CONTACTITEM_STATUS)),
						1);

				// Save list
				safeSave();
			}
		}
	}

	// Adds new group
	static public void addGroup(ContactListGroupItem gItem)
	{
		synchronized (_this)
		{
			gItems.addElement(gItem);
			if (!Options.getBoolean(Options.OPTION_USE_GROUPS))
				return;
			TreeNode groupNode = tree.addNode(null, gItem);
			gNodes.put(new Integer(gItem.getId()), groupNode);
			safeSave();
		}
	}

	// removes existing group 
	static public void removeGroup(ContactListGroupItem gItem)
	{
		synchronized (_this)
		{
			ContactItem cItem;
			for (int i = cItems.size()-1; i >= 0; i--)
			{
				cItem = getCItem(i);
				if (cItem.getIntValue(ContactItem.CONTACTITEM_GROUP) == gItem.getId())
				{
					if (isOnlineStatus(cItem.getIntValue(ContactItem.CONTACTITEM_STATUS)))
						onlineCounter--;
					cItems.removeElementAt(i);
					invalidateUinIndex();
				}
			}
			cItem = null;
			Integer groupId = new Integer(gItem.getId());
			if (Options.getBoolean(Options.OPTION_USE_GROUPS))
			{
				TreeNode node = (TreeNode) gNodes.get(groupId);
				tree.deleteChild(tree.getRoot(), tree.getIndexOfChild(tree.getRoot(), node));
				gNodes.remove(groupId);
			}
			gItems.removeElement(gItem);
			safeSave();
		}
	}

	static public ContactItem createTempContact(String uin)
	{
		synchronized (_this)
		{
			ContactItem cItem = getItembyUIN(uin);

			if (cItem != null) return cItem;

			try
			{
				cItem = new ContactItem(0, 0, uin, uin, false, true);
			} catch (Exception e)
			{
				// Message from non-icq contact
				return null;
			}
			cItems.addElement(cItem);
			invalidateUinIndex();
			cItem.setBooleanValue(ContactItem.CONTACTITEM_IS_TEMP, true);
			return cItem;
		}
	}

	/* Adds the given message to the message queue of the contact item
	 identified by the given UIN */
	// Bridge build: the user is reading this very chat right now - it is on
	// screen and the keys were touched within the last 20 seconds. No point in
	// a sound or a buzz for a message that is being read as it arrives.
	// Screen visibility alone does not show that the user is reading;
	// require recent key activity as well.
	static public boolean readingChat(String uin)
	{
		return !FlipState.notificationLocked() && ChatHistory.chatHistoryShown(uin)
				&& VirtualList.idleMillis() < READING_IDLE_MS;
	}
	private static final long READING_IDLE_MS = 20 * 1000L;

	static public boolean addMessage(Message message)
	{
		synchronized (_this)
		{
			String uin = message.getSndrUin();
			
			ContactItem cItem = getItembyUIN(uin);
			
//#sijapp cond.if modules_ANTISPAM="true"#			
			if (cItem == null 
				|| cItem.getBooleanValue(ContactItem.CONTACTITEM_NO_AUTH|ContactItem.CONTACTITEM_IS_TEMP) // This is hack. Don't do like this
				|| cItem.getIntValue(ContactItem.CONTACTITEM_GROUP) == 0) 
			{
				if (message.needCheckForSpam()) 
				{
					boolean checked = antiSpamCheckContactFor(uin, message.getText());
					if (!checked) return false;
				}
			}
//#sijapp cond.end#
			
			/* Create a temporary contact entry if no contact entry could be found
			 do we have a new temp contact */
			if (cItem == null)
				cItem = createTempContact(uin);
			if (cItem == null) return false;

			// Apply the bridge's name before creating the chat and its first
			// message header. Keep explicit local/roster aliases; no profile,
			// server rename or RMS write is needed for a temporary contact.
			String senderName = message.getSenderName();
			message.setSenderName(null);
			String oldName = cItem.getStringValue(ContactItem.CONTACTITEM_NAME);
			boolean renamed = senderName != null && senderName.length() != 0
					&& (oldName == null || oldName.length() == 0 || uin.equals(oldName));
			if (renamed)
			{
				cItem.setStringValue(ContactItem.CONTACTITEM_NAME, senderName);
				ChatHistory.contactRenamed(uin, senderName);
			}

			/* Add message to chat */
			if (message.isOutgoingCopy())
			{
				ChatHistory.addMyMessage(cItem, message.getText(), message.getNewDate(),
						cItem.getStringValue(ContactItem.CONTACTITEM_NAME), -1, message);
				cItem.setBooleanValue(ContactItem.CONTACTITEM_HAS_CHAT, true);
				contactChanged(cItem, true, renamed);
				return false; // No incoming alert, vibration or unread count.
			}
			boolean wasUnread = cItem.isContainingUnreadMessages();
			ChatHistory.addMessage(cItem, message);

			/* Notify splash canvas */
			SplashCanvas.messageAvailable();

			/* Notify user */
			lastAlertAllowed =
//#sijapp cond.if modules_MOTOMAGX="true"#
					!message.isSilent() &&
//#sijapp cond.end#
					MessageAlerts.allowed() && messageAlertGate();
			if (!treeBuilt && lastAlertAllowed) needPlayMessNotif = true;
//#sijapp cond.if target isnot "DEFAULT" #
			else if (!readingChat(uin) && lastAlertAllowed) playSoundNotification(SOUND_TYPE_MESSAGE);
//#sijapp cond.end #

			/* Flag contact as having chat */
			cItem.setBooleanValue(ContactItem.CONTACTITEM_HAS_CHAT, true);

			/* Increment messages count for group */
			ContactListGroupItem gItem = getGroupById(cItem
					.getIntValue(ContactItem.CONTACTITEM_GROUP));
			if (gItem != null && wasUnread != cItem.isContainingUnreadMessages())
				gItem.changeMessCount(cItem.isContainingUnreadMessages() ? 1 : -1);

			/* Update tree */
			contactChanged(cItem, true, renamed);
		}
		return true;
	}

//#sijapp cond.if target!="DEFAULT"#

	////////////////////////////////////
	//                                //
	//    Sound Notification stuff    //
	//                                //
	////////////////////////////////////
	
	private static Vector soundQueue = new Vector(2);
	private static volatile Player soundPlayer;

	// TeleMotoMax: плеер уведомления закрывается по концу звука; если телефон
	// конец не сообщил, закроем сами через несколько секунд — иначе плеер
	// висит, playerFree не сбрасывается, и звуков больше нет до перезапуска.
	private static Timer soundTimer;
	private static TimerTask soundWatch;

	private static void watchPlayer(final Player p)
	{
		if (soundWatch != null) soundWatch.cancel();
		if (soundTimer == null) soundTimer = new Timer();
		soundWatch = new TimerTask() {
			public void run()
			{
				finishSound(p);
			}
		};
		soundTimer.schedule(soundWatch, 8000L);
	}
	
	private static void startPlayer(Player player)
	{
		try
		{
			if (player != null)
			{
				if (player.getState() == Player.UNREALIZED)
				{
					player.prefetch();
					player.realize();
				}

				if (player.getState() != Player.CLOSED)
				{
					Thread.sleep(0);
					player.start();
				}
			} else {
				playerFree = true;
			}
			Thread.sleep(0);
		}
		catch (MediaException e)
		{
			discardPlayer(player);
		}
		catch (Throwable e)
		{
			discardPlayer(player);
		}
	}

	private static void discardPlayer(Player player)
	{
		if (player == soundPlayer) finishSound(player);
		else
		{
			try { if (player != null) player.close(); } catch (Throwable ignore) {}
			finishSound(null);
		}
	}

	private static void finishSound(Player player)
	{
		TimerTask watch;
		synchronized (soundQueue)
		{
			if (player != soundPlayer || (player == null && playerFree)) return;
			soundPlayer = null;
			playerFree = false; // close the old native player before starting another
			watch = soundWatch;
			soundWatch = null;
		}
		if (watch != null) watch.cancel();
		try { if (player != null) { player.removePlayerListener(_this); player.close(); } } catch (Throwable ignore) {}
		String next = null;
		int volume = 0;
		synchronized (soundQueue)
		{
			if (!soundQueue.isEmpty())
			{
				next = (String)soundQueue.elementAt(0);
				volume = ((Integer)soundQueue.elementAt(1)).intValue();
				soundQueue.removeAllElements();
			}
			playerFree = next == null;
		}
		if (next != null) playSound_Internal(next, volume);
	}


	private static void playSound_Internal(String fileName, int volume)
	{

		try
		{
			//Siemens 65-75 bugfix
//#sijapp cond.if target is "SIEMENS2"#
			Player p1 = createPlayer("silence.wav");
			setVolume(p1,100);
			p1.start();
			p1.close();
			playerFree = true;
//#sijapp cond.end#
			Player p = createPlayer(fileName);
			if (p == null)
			{
				finishSound(null);
				// Some MIDP runtimes provide single beeps without a tone sequencer.
				if (Manager.TONE_DEVICE_LOCATOR.equals(fileName))
					try { Manager.playTone(ToneControl.C4, 500, volume); } catch (Throwable ignore) {}
				return;
			}
			setVolume(p, volume);
			startPlayer (p);
		}
		catch (Throwable e) { finishSound(soundPlayer); }
	}
	
	private static void playSound(String fileName, int volume)
	{
		synchronized (soundQueue)
		{
			if (!playerFree)
			{
				// An incoming message must not replace a pending connection warning.
				if (!soundQueue.isEmpty() && Manager.TONE_DEVICE_LOCATOR.equals(soundQueue.elementAt(0))) return;
				// Keep one follow-up alert with the latest profile, not every beep.
				Integer level;
				try { level = new Integer(volume); } catch (OutOfMemoryError failure) { return; }
				soundQueue.removeAllElements();
				soundQueue.addElement(fileName);
				soundQueue.addElement(level);
				return;
			}
			playerFree = false; // reserve before native MMAPI calls; no lock during I/O
		}
		playSound_Internal(fileName, volume);
	}

	// Reaction to player events. (Thanks to Alexander Barannik for idea!)
	public void playerUpdate(final Player player, final String event, Object eventData)
	{
		if (event.equals(PlayerListener.END_OF_MEDIA) || event.equals(PlayerListener.CLOSED))
			finishSound(player);
	}

	/* Creates player for file 'source' */
	static private Player createPlayer(String source)
	{
		Player p = null;
		try
		{
			boolean tones = Manager.TONE_DEVICE_LOCATOR.equals(source);
			p = tones ? Manager.createPlayer(Manager.TONE_DEVICE_LOCATOR) : Util.createPlayer(source);
			if (p == null) return null;
			p.realize();
			if (tones)
			{
				ToneControl control = (ToneControl)p.getControl("ToneControl");
				if (control == null) throw new MediaException("ToneControl unavailable");
				// One second: C5, G4, C4. No recording, decoder or extra thread.
				control.setSequence(new byte[] {
					ToneControl.VERSION, 1, ToneControl.TEMPO, 30, ToneControl.RESOLUTION, 64,
					ToneControl.C4 + 12, 8, ToneControl.SILENCE, 2,
					ToneControl.C4 + 7, 8, ToneControl.SILENCE, 2, ToneControl.C4, 12
				});
			}
			p.prefetch();
			updateStopTime(p);
			soundPlayer = p;
			playerFree = false;
			p.addPlayerListener(_this);
			watchPlayer(p);
		} catch (Throwable e)
		{
			discardPlayer(p);
			return null;
		}
		return p;
	}
	
	// sets volume for player
	static private void setVolume(Player p, int value) throws MediaException
	{
		VolumeControl c = (VolumeControl) p.getControl("VolumeControl");
		if (c != null) c.setLevel(value);
		}

	static private void updateStopTime(Player p)
	{
		StopTimeControl c = (StopTimeControl) p.getControl("StopTimeControl");
		if (c != null) c.setStopTime(stopTime);
	}

	synchronized static public void BeginTyping(String uin, boolean type)
	{
		ContactItem item = getItembyUIN(uin);
		if (item == null) return;

		// If the user does not have it add the typing capability
		if (!item.hasCapability(Icq.CAPF_TYPING)) item.addCapability(Icq.CAPF_TYPING);
		boolean wasTyping = item.isTyping();
		item.BeginTyping(type);
		
		// Звук — только когда набор начался: мост повторяет уведомление,
		// пока собеседник пишет, и телефон пищал бы раз в несколько секунд.
		if (type && !wasTyping) playSoundNotification(ContactList.SOUND_TYPE_TYPING);
		
		if (ChatHistory.chatHistoryShown(uin)) ChatHistory.getChatHistoryAt(uin).BeginTyping(type);
		else tree.repaint();
	}
	
	// Play a sound notification
	static public void playSoundNotification(int notType)
	{
		// Drop suppressed notifications before a beep, player, or queue entry.
		if (notType == SOUND_TYPE_MESSAGE && !MessageAlerts.allowed()) return;
		synchronized (_this)
		{
			if (Options.getBoolean(Options.OPTION_SILENT_MODE)) return;

			int mode, volume, tone;
			String file;
			if (notType == SOUND_TYPE_MESSAGE)
			{
				// Take one lock-state snapshot so mode, file and volume agree.
				boolean locked = FlipState.notificationLocked();
				mode = locked ? Options.getInt(Options.OPTION_MESS_NOTIF_MODE)
						: (int) Options.getLong(Options.OPTION_MESS_UNLOCKED_MODE);
				volume = locked ? Options.getInt(Options.OPTION_MESS_NOTIF_VOL)
						: (int) Options.getLong(Options.OPTION_MESS_UNLOCKED_VOL);
				file = mode == 2 ? Options.getString(locked ? Options.OPTION_MESS_NOTIF_FILE
						: Options.OPTION_MESS_UNLOCKED_FILE) : null;
				tone = ToneControl.C4;
			}
			else if (notType == SOUND_TYPE_TYPING)
			{
				mode = Options.getInt(Options.OPTION_TYPING_MODE) - 1;
				volume = Options.getInt(Options.OPTION_TYPING_VOL);
				file = mode == 2 ? Options.getString(Options.OPTION_TYPING_FILE) : null;
				tone = ToneControl.C4 + 7;
			}
			else if (notType == SOUND_TYPE_DISCONNECT)
			{
				if (Options.getLong(Options.OPTION_DISCONNECT_SOUND) == 0) return;
				long level = Options.getLong(Options.OPTION_DISCONNECT_VOL);
				if (level <= 0) return;
				volume = level > 100 ? 100 : (int)level;
				mode = 2;
				file = Manager.TONE_DEVICE_LOCATOR;
				tone = ToneControl.C4;
			}
			else return;
			if (mode == 1)
			{
				try { Manager.playTone(tone, 500, volume); }
				catch (Throwable ignore) {}
			}
			else if (mode == 2) playSound(file, volume);
		}
	}

	static public boolean changeSoundMode(boolean activate)
	{
		boolean newValue = !Options.getBoolean(Options.OPTION_SILENT_MODE);
		Options.setBoolean(Options.OPTION_SILENT_MODE, newValue);
		Options.safeSave();
		Alert alert = new Alert(null, ResourceBundle
				.getString(newValue ? "#sound_is_off" : "#sound_is_on"), null,
				null);
		alert.setTimeout(1000);
		
		if (activate) tree.activate(Jimm.display, alert);
		else 
		{
			Jimm.display.setCurrent(alert, Jimm.display.getCurrent());
			Jimm.setBkltOn(false);
		}
		return newValue;
	}

//#sijapp cond.end#

	static ContactItem lastChatItem = null;

	public void vtGetItemDrawData(TreeNode src, ListItem dst)
	{
		ContactListItem item = (ContactListItem) src.getData();
		dst.text            = item.getText();
		dst.leftImage       = item.getLeftImage(src.getExpanded());
		dst.rightImage      = null;
		dst.secondLeftImage = null;
		dst.color           = item.getTextColor();
		dst.fontStyle       = item.getFontStyle();
	}

	public static ContactItem getSelectedContact()
	{
		TreeNode node = tree.getCurrentItem();
		return
			  ((node != null) && (node.getData() instanceof ContactItem)) 
			? (ContactItem) node.getData()
			: null;
	}

	// Returns number of unread messages 
	static protected boolean getUnreadMessCount()
	{
		int count = cItems.size();
		for (int i = 0; i < count; i++)
			if (getCItem(i).isContainingUnreadMessages()) return true;
		return false;
	}

	static public int unreadCount(ContactListGroupItem group)
	{
		int count = 0;
		for (int i = 0; i < cItems.size(); i++)
		{
			ContactItem item = getCItem(i);
			if (item.isContainingUnreadMessages() && group.containsGroup(getGroupById(item.getIntValue(ContactItem.CONTACTITEM_GROUP)))) count++;
		}
		return count;
	}

	static public ContactItem[] getItems(ContactListGroupItem group)
	{
		Vector data = new Vector();
		int gid = group.getId();
		int size = getSize();
		ContactItem item;
		for (int i = 0; i < size; i++)
		{
			item = getCItem(i);
			if (item.getIntValue(ContactItem.CONTACTITEM_GROUP) == gid)
				data.addElement(item);
		}
		item = null;
		ContactItem[] result = new ContactItem[data
				.size()];
		data.copyInto(result);
		return result;
	}

	// Command listener
	public void commandAction(Command c, Displayable d)
	{
		
		// Activate main menu
		if (c == JimmUI.cmdMenu)
		{
			MainMenu.activateMenu();
		}

		// Contact item has been selected
		else if (c == JimmUI.cmdSelect)
		{
			TreeNode node = tree.getCurrentItem();
			if (node == null) return;
			ContactListItem item = (ContactListItem) node.getData();
			
			if (item instanceof ContactItem)
			{
				// Activate the contact item menu
				//#sijapp cond.if target is "RIM"#
				//#			LED.setState(LED.STATE_OFF);
				//#sijapp cond.end#

				lastChatItem = (ContactItem) item;
				lastChatItem.activate();
			}
			
			if (item instanceof ContactListGroupItem)
			{
				boolean newExpanded = !node.getExpanded();
				if (!newExpanded)
				{
					ContactListGroupItem gItem = (ContactListGroupItem)item;
					gItem.setMessCount(unreadCount(gItem));
				}
				tree.setExpandFlag(node, newExpanded);
			}
		}
	}
	
	static private boolean checkIfIdExists(int id)
	{
		ContactItem ci;
		for (int i = cItems.size()-1; i >= 0; i--)
		{
			ci = getCItem(i);
			if (ci.getIntValue(ContactItem.CONTACTITEM_ID) == id) return true;
			if (ci.getIntValue(ContactItem.CONTACTITEM_INV_ID) == id) return true;
			if (ci.getIntValue(ContactItem.CONTACTITEM_VIS_ID) == id) return true;
			if (ci.getIntValue(ContactItem.CONTACTITEM_IGN_ID) == id) return true;
		}
		ci = null;
		
		ContactListGroupItem gi;
		for (int i = gItems.size()-1; i >= 0; i--)
		{
			gi = (ContactListGroupItem)gItems.elementAt(i);
			if (gi.getId() == id) return true;
		}
		gi = null;
	
		return false;
	}
	
	static public int generateNewIdForBuddy()
	{
		int range = 0x6FFF;
		Random rand = new Random(System.currentTimeMillis());
		int randint = 0;
		
		do
		{
			randint = rand.nextInt();
			if (randint < 0) randint = randint * (-1);
			randint = randint % range + 4096;
		} 
		while ( checkIfIdExists(randint) );
		
		return randint;
	}

//#sijapp cond.if modules_ANTISPAM="true" #	
	static private final String ANTISPAM_RMS_NAME = "antispam_";
	static private final int ANTISPAM_RMS_VERS = 1;
	
	static private final Hashtable antiSpamList = new Hashtable();
	static private final Object antiSpamTrue = new Object();
	static private final Object antiSpamAnsSent = new Object();
	
	static public boolean antiSpamCheckContactFor(String uin, String message)
	{
		if (Options.getBoolean(Options.OPTION_ANTI_SPAM) == false) return true;
		
		Object state = antiSpamList.get(uin);
		
		if (state == antiSpamTrue) return true;
		
		if (state == antiSpamAnsSent)
		{
			if (message != null && Options.getString(Options.OPTION_ANTI_SPAM_ANS).equals(message.trim()))
			{
				antiSpamSendMess(uin, ResourceBundle.getString("antispam_good"));
				antiSpamList.put(uin, antiSpamTrue);
				antiSpamSaveList();
			}
			return false;
		}
		else
		{
			long status = Options.getLong(Options.OPTION_ONLINE_STATUS);
			if (status != ContactList.STATUS_INVIS_ALL && status != ContactList.STATUS_INVISIBLE)
			{
				String messText = ResourceBundle.getString("antispam_mess")+Options.getString(Options.OPTION_ANTI_SPAM_QUESTION);
				boolean ok = antiSpamSendMess(uin, messText);
				if (ok) antiSpamList.put(uin, antiSpamAnsSent);
			}
		}
		
		return false;
	}
	
	static private boolean antiSpamSendMess(String uin, String text)
	{
		ContactItem ci = new ContactItem();
		ci.setStringValue(ContactItem.CONTACTITEM_UIN, uin);
		PlainMessage plainMsg = new PlainMessage(Options.getString(Options.OPTION_UIN), ci, Message.MESSAGE_TYPE_NORM, Util.createCurrentDate(false), text);
		try
		{
			Icq.requestAction(new SendMessageAction(plainMsg));
		} catch (JimmException e)
		{
			return false;
		}
		return true;
	}
	
	static public void antiSpamSaveList()
	{
		try
		{
			ByteArrayOutputStream baos = new ByteArrayOutputStream();
			DataOutputStream dos = new DataOutputStream(baos);
			
			dos.writeInt(ANTISPAM_RMS_VERS);
			
			int size = 0;
			Enumeration e = antiSpamList.keys();
			while (e.hasMoreElements())
				if (antiSpamList.get(e.nextElement()) == antiSpamTrue) size++;
			
			System.out.println("antiSpamSaveList, size="+size);
			dos.writeInt(size);
			
			e = antiSpamList.keys();
			String uin;
			while (e.hasMoreElements())
			{
				uin = (String)e.nextElement();
				if (antiSpamList.get(uin) == antiSpamTrue) dos.writeUTF(uin);
			}
			
			Util.saveStreamToRms(baos.toByteArray(), ANTISPAM_RMS_NAME, null);
		}
		catch (Exception e)
		{
			e.printStackTrace();
		}
	}
	
	static public void antiSpamLoadList()
	{
		antiSpamList.clear();
		
		DataInputStream dis = Util.getRmsInputStream(ANTISPAM_RMS_NAME, null);
		if (dis == null) return;
		
		try
		{
			int vers = dis.readInt();
			
			if (vers != ANTISPAM_RMS_VERS) return;
			
			int count = dis.readInt();
			String uin;
			for (int i = 0; i < count; i++)
			{
				uin = dis.readUTF();
				antiSpamList.put(uin, antiSpamTrue);
			}
		}
		catch (Exception e)
		{
			e.printStackTrace();
		}
	}
//#sijapp cond.end#
	
}
