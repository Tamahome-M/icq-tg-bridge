package jimm;

import javax.microedition.lcdui.Command;
import javax.microedition.lcdui.CommandListener;
import javax.microedition.lcdui.Displayable;
import DrawControls.ListItem;
import DrawControls.VirtualList;
import DrawControls.VirtualListCommands;
import jimm.util.ResourceBundle;

/** Keep only the tokens while choosing or viewing a single album photo. */
final class PhotoAlbum extends VirtualList implements JimmScreen, CommandListener, VirtualListCommands
{
	private final String uin;
	private final byte[] tokens;
	private final JimmScreen back;
	private final String[] labels;

	PhotoAlbum(String uin, byte[] tokens, JimmScreen back)
	{
		super(ResourceBundle.getString("show_photo"));
		this.uin = uin;
		this.tokens = tokens;
		this.back = back;
		int count = tokens.length / 16;
		labels = new String[count];
		String label = ResourceBundle.getString("cam_photo");
		for (int i = 0; i < count; i++)
			labels[i] = label + " " + (i + 1) + "/" + count;
		JimmUI.setColorScheme(this, false, -1, true);
		setMode(CURSOR_MODE_ENABLED);
		addCommandEx(JimmUI.cmdBack, MENU_TYPE_LEFT_BAR);
		addCommandEx(JimmUI.cmdSelect, MENU_TYPE_RIGHT_BAR);
		setCommandListener(this);
		setVLCommands(this);
	}

	protected int getSize() { return labels.length; }
	protected void get(int index, ListItem item)
	{
		item.text = labels[index];
		item.color = getTextColor();
	}
	public void activate() { activate(Jimm.display); }
	public boolean isScreenActive() { return isActive(); }

	private void select()
	{
		int i = getCurrIndex();
		if (!isActive() || i < 0 || i >= labels.length) return;
		byte[] token = new byte[16];
		System.arraycopy(tokens, i * 16, token, 0, 16);
		PhotoViewer.show(uin, token, this);
	}

	public void commandAction(Command c, Displayable d)
	{
		if (c == JimmUI.cmdBack) back.activate();
		else if (c == JimmUI.cmdSelect) select();
	}
	public void vlItemClicked(VirtualList sender) { select(); }
	public void vlCursorMoved(VirtualList sender) {}
	public void vlKeyPress(VirtualList sender, int key, int type) {}
}
