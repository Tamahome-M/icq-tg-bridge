package jimm;

import jimm.comm.Util;

/** Browser links for videos and complete audio tracks carried in message text. */
public final class VideoLink
{
	public static final String LABEL = "[видео]";
	private static final String PREFIX = LABEL + "(";
	private static final String AUDIO = "[аудио]";
	private static final String AUDIO_PREFIX = AUDIO + "(";

	public static int start(String text)
	{
		if (text == null) return -1;
		int start = text.indexOf('[');
		while (start >= 0)
		{
			int from;
			if (text.startsWith(PREFIX, start)) from = start + PREFIX.length();
			else if (isAudio(text, start)) from = start + AUDIO_PREFIX.length();
			else { start = text.indexOf('[', start + 1); continue; }
			int end = text.indexOf(')', from);
			if (end > from && end - from <= 2048)
			{
				boolean valid = text.startsWith("http://", from) || text.startsWith("https://", from);
				for (int i = from; valid && i < end; i++)
				{
					char ch = text.charAt(i);
					if (ch <= ' ' || ch == '<' || ch == '>' || ch == '"') valid = false;
				}
				if (valid) return start;
			}
			start = text.indexOf('[', from);
		}
		return -1;
	}

	static boolean isAudio(String text, int start)
	{
		return start >= 0 && text.startsWith(AUDIO_PREFIX, start);
	}

	public static int end(String text)
	{
		int start = start(text);
		return start < 0 ? -1 : text.indexOf(')', start) + 1;
	}

	public static String url(String text)
	{
		return url(text, start(text));
	}

	static String url(String text, int start)
	{
		return start < 0 ? null : text.substring(text.indexOf('(', start) + 1, text.indexOf(')', start));
	}

	/** The browser URL belongs in VideoMenu, ordinary caption links stay visible. */
	public static String visibleText(String text)
	{
		return visibleText(text, start(text));
	}

	static String visibleText(String text, int start)
	{
		if (start < 0) return text;
		int end = text.indexOf(')', start) + 1;
		if (isAudio(text, start))
		{
			// The bridge follows the link with the original track name and caption.
			int body = end;
			while (body < text.length() && text.charAt(body) <= ' ') body++;
			if (body < text.length()) return text.substring(0, start) + text.substring(body);
			return text.substring(0, start) + AUDIO;
		}
		return text.substring(0, start) + LABEL + text.substring(end);
	}

	/** Check caption links in the original ranges without copying the caption. */
	public static boolean hasVisibleURL(String text)
	{
		int start = start(text);
		if (start < 0) return Util.hasURL(text);
		return Util.hasURL(text, 0, start)
				|| Util.hasURL(text, text.indexOf(')', start) + 1, text.length());
	}

	public static void open(String url)
	{
		try { Jimm.jimm.platformRequest(url); }
		catch (Exception e) { ConnLog.note("не удалось открыть ссылку в браузере"); }
	}
}
