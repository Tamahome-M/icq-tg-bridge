import java.io.*;
import java.lang.reflect.*;
import java.lang.management.ManagementFactory;
import java.util.*;
import javax.microedition.lcdui.*;
import DrawControls.*;
import jimm.*;
import jimm.comm.*;

public final class ClientPresenceTest {
    static void check(boolean ok,String why){if(!ok)throw new AssertionError(why);}
    static Field field(Class c,String name)throws Exception{Field f=c.getDeclaredField(name);f.setAccessible(true);return f;}
    static void invoke(Class c,String name)throws Exception{Method m=c.getDeclaredMethod(name);m.setAccessible(true);m.invoke(null);}
    static class Rows extends Vector {int rebuilds;public synchronized void removeAllElements(){rebuilds++;super.removeAllElements();}}
    static VirtualTree tree;static Vector contacts;static Rows rows;
    static byte[] read(String path)throws Exception{
        FileInputStream in=new FileInputStream(path);byte[] data=new byte[(int)new File(path).length()];
        new DataInputStream(in).readFully(data);in.close();return data;
    }
    static void reset(boolean hidden)throws Exception{
        reset(hidden, false);
    }
    static class Roster extends Vector {
        int membershipChecks;
        public int indexOf(Object item) {
            int at = super.indexOf(item);
            membershipChecks += at < 0 ? size() : at + 1;
            return at;
        }
    }
    static class CountingList extends ContactList {
        int comparisons;
        public int vtCompareNodes(TreeNode a, TreeNode b) {
            comparisons++;
            return super.vtCompareNodes(a,b);
        }
    }
    static class CountedContact extends ContactItem {
        static int uinReads;
        CountedContact(String uin,int group,String name){
            super(Integer.parseInt(uin),group,uin,name,false,true);
        }
        public int getUIN(){uinReads++;return super.getUIN();}
    }
    static CountingList list;
    static void reset(boolean hidden, boolean large)throws Exception{
        Options.setBoolean(Options.OPTION_USE_GROUPS,true);
        Options.setBoolean(Options.OPTION_CL_HIDE_OFFLINE,hidden);
        Options.setBoolean(Options.OPTION_CL_HIDE_EMPTY,false);
        Options.setInt(Options.OPTION_CL_SORT_BY,ContactList.SORT_BY_STATUS);
        list=new CountingList();
        Vector groups=new Vector();
        if (large) {
            for (int i=0;i<11;i++) groups.addElement(new ContactListGroupItem(i+1,
                (i<6?"Telegram/Work/":i<9?"MAX/":"eXpress/")+i));
        } else {
            groups.addElement(new ContactListGroupItem(1,"Telegram/Work/Forum"));
            groups.addElement(new ContactListGroupItem(2,"MAX"));
        }
        contacts=new Roster();
        for(int i=0;i<(large?321:97);i++){
            String uin=String.valueOf(1000001+i),name="Contact "+(1000+i);
            ContactItem c=large?new CountedContact(uin,1+i%11,name)
                    :new ContactItem(Integer.parseInt(uin),i<65?1:2,uin,name,false,true);
            c.setIntValue(ContactItem.CONTACTITEM_STATUS,ContactList.STATUS_OFFLINE);contacts.addElement(c);
        }
        field(ContactList.class,"gItems").set(null,groups);field(ContactList.class,"cItems").set(null,contacts);
        field(ContactList.class,"onlineCounter").setInt(null,0);
        ContactList.optionsChanged(true,true);invoke(ContactList.class,"buildTree");invoke(ContactList.class,"sortAll");
        tree=(VirtualTree)ContactList.getVisibleContactListRef();
        for(Enumeration e=((Hashtable)field(ContactList.class,"gNodes").get(null)).elements();e.hasMoreElements();)
            tree.setExpandFlag((TreeNode)e.nextElement(),true);
        Method size=VirtualTree.class.getDeclaredMethod("getSize");size.setAccessible(true);size.invoke(tree);
        tree.activate(Jimm.display);
        rows=new Rows();rows.addAll((Vector)field(VirtualTree.class,"drawItems").get(tree));
        field(VirtualTree.class,"drawItems").set(tree,rows);
        UiQueueProbe.reset(Display.queued);
    }
    static int status(int i){return i%10==0?ContactList.STATUS_OFFLINE:i%3==0?ContactList.STATUS_AWAY:ContactList.STATUS_ONLINE;}
    static void sorted(TreeNode root){
        sorted(root,true);
    }
    static void sorted(TreeNode root, boolean byStatus){
        ContactItem previous=null;
        for(int i=0;i<root.size();i++){
            Object data=root.elementAt(i).getData();
            if(data instanceof ContactItem){
                ContactItem current=(ContactItem)data;
                if(previous!=null){
                    int weights=byStatus?previous.getSortWeight()-current.getSortWeight():0;
                    check(weights<0 || weights==0 && previous.getSortText().compareTo(current.getSortText())<=0,
                            "presence sort order changed");
                }
                previous=current;
            } else sorted(root.elementAt(i),byStatus);
        }
    }
    static int visible(TreeNode root){int count=0;for(int i=0;i<root.size();i++){
        TreeNode node=root.elementAt(i);count+=node.getData() instanceof ContactItem?1:visible(node);
    }return count;}
    static void verify(boolean hidden)throws Exception{
        int online=0;for(int i=0;i<97;i++){
            ContactItem c=(ContactItem)contacts.elementAt(i);
            check(c.getIntValue(ContactItem.CONTACTITEM_STATUS)==status(i),"contact status lost at "+i);
            if(status(i)!=ContactList.STATUS_OFFLINE)online++;
            check((c.getIntValue(ContactItem.CONTACTITEM_CAPABILITIES)&Icq.CAPF_TYPING)!=0,"typing capability lost");
            check(Arrays.equals(c.getBytesArray(ContactItem.CONTACTITEM_BUDDYICON_HASH),new byte[]{7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7}),"avatar hash lost");
            check(c.getIntValue(ContactItem.CONTACTITEM_ONLINE)==3600,"online time lost");
        }
        check(field(ContactList.class,"onlineCounter").getInt(null)==online,"global online count changed");
        check(visible(tree.getRoot())==(hidden?online:97),"hidden offline membership changed");
        sorted(tree.getRoot());
        if(!hidden){
            Vector syn=(Vector)field(ContactList.class,"synItems").get(null);
            for(int i=0;i<syn.size();i++){
                ContactListGroupItem group=(ContactListGroupItem)syn.elementAt(i);
                if(group.getName().equals("Telegram"))check(group.getOnlineCount()==58,"parent online count lost");
            }
        }
    }
    static void dispatch(byte[] data)throws Exception{
        Method method=ActionListener.class.getDeclaredMethod("forward",Packet.class);method.setAccessible(true);
        method.invoke(new ActionListener(),new SnacPacket(3,11,1,new byte[0],data));
    }
    static int loginStatus(int i) {
        if (i%11==0) return ContactList.STATUS_INVISIBLE;
        if (i%5==0) return ContactList.STATUS_OFFLINE;
        return i%3==0 ? ContactList.STATUS_AWAY : ContactList.STATUS_ONLINE;
    }
    static void liveNameSort(byte[] initial, byte[] live, byte[] departed)throws Exception{
        reset(true);
        Options.setInt(Options.OPTION_CL_SORT_BY,ContactList.SORT_BY_NAME);
        ContactList.optionsChanged(false,true);
        invoke(ContactList.class,"sortAll");
        dispatch(initial);Display.flush();
        ContactItem first=(ContactItem)contacts.elementAt(0);
        ContactItem fourth=(ContactItem)contacts.elementAt(3);
        TreeNode cursor=tree.findNodeByData(null,contacts.elementAt(1));tree.setCurrentItem(cursor);
        check(tree.findNodeByData(null,first)==null && tree.findNodeByData(null,fourth)!=null,"initial filtered rows");
        DataInputStream frames=new DataInputStream(new ByteArrayInputStream(live));
        byte[] update=new byte[frames.readUnsignedShort()];
        frames.readFully(update);dispatch(update);Display.flush();
        check(tree.findNodeByData(null,first)!=null && tree.findNodeByData(null,fourth)==null,"live filter change");
        check(tree.getCurrentItem()==cursor,"live filter moved the selected contact");
        sorted(tree.getRoot(),false);
        byte[] empty=new byte[16];
        int key=ContactItem.CONTACTITEM_BUDDYICON_HASH;
        check(Arrays.equals(first.getBytesArray(key),empty) && Arrays.equals(fourth.getBytesArray(key),empty),
                "arrived without an avatar failed to clear a previous hash");
        update=new byte[frames.readUnsignedShort()];
        frames.readFully(update);dispatch(update);Display.flush();
        byte[] refreshed=new byte[16];Arrays.fill(refreshed,(byte)9);
        check(Arrays.equals(first.getBytesArray(key),refreshed) && Arrays.equals(fourth.getBytesArray(key),empty),
                "refreshing one avatar changed another contact's empty hash");
        PresenceUpdate.apply(departed,false);
        check(Arrays.equals(first.getBytesArray(key),refreshed),"departed cleared the new hash");
    }
    static int appliedRecords(){
        int applied=0;
        for(int i=0;i<contacts.size();i++){
            ContactItem c=(ContactItem)contacts.elementAt(i);
            if((c.getIntValue(ContactItem.CONTACTITEM_CAPABILITIES)&Icq.CAPF_TYPING)!=0) applied++;
        }
        return applied;
    }
    static void pendingKey(java.util.List<byte[]> packets, boolean baseline)throws Exception{
        reset(false,true);
        final int[] observed={-1,-1};
        // Four full frames fit within the 16 KiB UI queue on both clients.
        for(int i=0;i<4;i++){
            dispatch(packets.get(i));
            if(i==0)MainThread.runSerially(new Runnable(){
                public void run(){observed[0]=appliedRecords();}
            });
        }
        // MIDP has a key event ready just behind the posted MainThread callback.
        Jimm.display.callSerially(new Runnable(){ public void run(){observed[1]=appliedRecords();} });
        Display.flush();
        check(observed[0]==20,"a non-presence UI task overtook the wire sequence");
        check(appliedRecords()==80 && Display.queued.isEmpty(),"backlog did not drain");
        System.out.println("METRIC queued login, statuses processed before waiting key event="+observed[1]);
        if(!baseline)check(observed[1]==20,"presence backlog monopolized a UI callback");
    }
    static void loginBurst(String path, boolean baseline, boolean byStatus)throws Exception{
        reset(false,true);
        if(!byStatus){
            Options.setInt(Options.OPTION_CL_SORT_BY,ContactList.SORT_BY_NAME);
            ContactList.optionsChanged(false,true);invoke(ContactList.class,"sortAll");
        }
        TreeNode selected=tree.findNodeByData(null,contacts.elementAt(41));
        tree.setCurrentItem(selected);
        Roster roster=(Roster)contacts;
        roster.membershipChecks=rows.rebuilds=list.comparisons=CountedContact.uinReads=0;
        com.sun.management.ThreadMXBean meter=(com.sun.management.ThreadMXBean)
                ManagementFactory.getThreadMXBean();
        long thread=Thread.currentThread().getId();
        ArrayList<byte[]> packets=new ArrayList<byte[]>();
        DataInputStream input=new DataInputStream(new ByteArrayInputStream(read(path)));
        while(input.available()!=0) {
            byte[] packet=new byte[input.readUnsignedShort()];input.readFully(packet);packets.add(packet);
        }
        long before=meter.getThreadAllocatedBytes(thread);
        for(byte[] packet:packets) { dispatch(packet); Display.flush(); }
        long allocated=meter.getThreadAllocatedBytes(thread)-before;
        System.out.println("METRIC login 321 contacts / 11 groups, sort by "+(byStatus?"status":"name")+": packets="+packets.size()
            +", roster membership comparisons="+roster.membershipChecks+", UIN reads="+CountedContact.uinReads
            +", sort comparisons="+list.comparisons
            +", visible-list rebuilds="+rows.rebuilds+", desktop JVM allocated bytes="+allocated);
        if(!baseline)check(roster.membershipChecks==0,"login searched the entire roster for known contacts");
        if(!baseline && !byStatus)check(list.comparisons==0,"presence sorted visible contacts by unchanged names");
        int[] online=new int[11];
        for(int i=0;i<contacts.size();i++) {
            ContactItem c=(ContactItem)contacts.elementAt(i);
            check(c.getIntValue(ContactItem.CONTACTITEM_STATUS)==loginStatus(i),"login status "+i);
            int avatar=i%4==0?0:i%251+1;
            byte[] hash=c.getBytesArray(ContactItem.CONTACTITEM_BUDDYICON_HASH);
            check(hash!=null && hash.length==16,"missing avatar state "+i);
            for(byte b:hash)check((b&255)==avatar,"wrong avatar hash "+i);
            if(ContactList.isOnlineStatus(loginStatus(i))) online[i%11]++;
        }
        int total=0;
        for(int i=0;i<online.length;i++) {
            check(ContactList.getGroupById(i+1).getOnlineCount()==online[i],"wrong group count "+i);
            total+=online[i];
        }
        check(field(ContactList.class,"onlineCounter").getInt(null)==total,"wrong total online");
        check(tree.getCurrentItem()==selected,"cursor lost during login");
        sorted(tree.getRoot(),byStatus);
        if(byStatus) pendingKey(packets,baseline);
    }
    static void run(String[] args)throws Exception{
        field(Options.class,"options").set(null,new Hashtable());invoke(Options.class,"setDefaults");
        Constructor constructor=MainThread.class.getDeclaredConstructor();constructor.setAccessible(true);constructor.newInstance();
        byte[] initial=read(args[0]),departed=read(args[1]);
        reset(false);
        for(int i=0;i<97;i++)ContactList.update(String.valueOf(1000001+i),status(i));
        int individual=rows.rebuilds;Display.flush();
        reset(false);TreeNode selected=tree.findNodeByData(null,contacts.elementAt(40));tree.setCurrentItem(selected);rows.rebuilds=0;
        dispatch(initial);
        check(Display.queued.size()==1 && UiQueueProbe.size()==1,"one packet produced per-contact UI tasks");
        check(((ContactItem)contacts.elementAt(1)).getIntValue(ContactItem.CONTACTITEM_STATUS)==ContactList.STATUS_OFFLINE,"comm thread updated UI state");
        Display.flush();verify(false);
        check(tree.getCurrentItem()==selected,"selected contact jumped during initial statuses");
        check(rows.rebuilds==1 && individual>=80,"batch still rebuilds tree per contact: "+rows.rebuilds);
        check(Display.queued.isEmpty(),"per-contact caption callbacks survived the batch");
        System.out.println("METRIC actual expanded tree: 97 statuses, visible-list rebuilds "+individual+" -> "+rows.rebuilds);
        reset(false);
        DataInputStream packets=new DataInputStream(new ByteArrayInputStream(read(args[2])));
        int packetCount=0;
        while(packets.available()!=0){
            byte[] packet=new byte[packets.readUnsignedShort()];packets.readFully(packet);
            dispatch(packet);Display.flush();packetCount++;
        }
        verify(false);check(packetCount==5 && rows.rebuilds==5,"bounded initial packets still rebuild per contact");
        System.out.println("METRIC bridge-sized batches: 97 statuses, five <=20-contact packets, visible-list rebuilds "+individual+" -> "+rows.rebuilds);
        // A live away/online change must reorder within the online contacts too.
        ContactList.update("1000002",ContactList.STATUS_AWAY);sorted(tree.getRoot());
        ContactList.update("1000002",ContactList.STATUS_ONLINE);sorted(tree.getRoot());
        PresenceUpdate.apply(departed,false);check(field(ContactList.class,"onlineCounter").getInt(null)==0,"departed batch count wrong");
        check(((ContactItem)contacts.elementAt(1)).getBytesArray(ContactItem.CONTACTITEM_BUDDYICON_HASH)[0]==7,"offline cleared avatar hash");
        reset(true);PresenceUpdate.apply(initial,true);verify(true);
        PresenceUpdate.apply(departed,false);check(visible(tree.getRoot())==0,"offline nodes stayed visible");
        reset(false);
        try{PresenceUpdate.apply(Arrays.copyOf(initial,initial.length-1),true);throw new AssertionError("truncated TLV accepted");}
        catch(JimmException expected){check(!expected.isCritical(),"malformed status disconnected main session");}
        check(field(ContactList.class,"presenceDepth").getInt(null)==0 && ((Vector)field(ContactList.class,"presenceGroups").get(null)).isEmpty(),"malformed batch retained lock/nodes");
        int before=Canvas.repaints;tree.setCaption("after error");check(Canvas.repaints>before,"malformed batch left tree repaint locked");
        // In-place capability ranges must agree with the old expand/merge path.
        byte[] old=new byte[32];System.arraycopy(Icq.CAP_MTN,0,old,0,16);System.arraycopy(Icq.CAP_UTF8,0,old,16,16);
        byte[] shortCaps={0x13,0x49,0x13,0x4E,0x12,0x34};byte[] frame=new byte[60];System.arraycopy(old,0,frame,3,32);System.arraycopy(shortCaps,0,frame,40,6);
        ContactItem first=(ContactItem)contacts.elementAt(0),second=(ContactItem)contacts.elementAt(1);
        Icq.parseCapabilities(first,Icq.mergeCapabilities(old,shortCaps));Icq.parseCapabilities(second,frame,3,32,40,6);
        check(first.getIntValue(ContactItem.CONTACTITEM_CAPABILITIES)==second.getIntValue(ContactItem.CONTACTITEM_CAPABILITIES),"range capabilities differ from legacy expansion");
        PresenceUpdate.apply(read(args[3]),true);
        check(second.getIntValue(ContactItem.CONTACTITEM_IDLE)==37
            && second.getIntValue(ContactItem.CONTACTITEM_SIGNON)==(int)Util.gmtTimeToLocalTime(1000),"idle/signon TLVs changed");
        System.out.println("PASS: actual ActionListener/UI/tree handle batched and live presence, exact status/capabilities/avatars/counters, sorted groups, preserved cursor, offline filtering and malformed-batch cleanup");
        liveNameSort(initial,read(args[4]),departed);
        loginBurst(args[5],"baseline".equals(args[6]),true);
        loginBurst(args[5],"baseline".equals(args[6]),false);
    }
    public static void main(String[] args){try{run(args);}catch(Throwable error){error.printStackTrace();System.exit(1);}finally{Jimm.getTimerRef().cancel();}System.exit(0);}
}
