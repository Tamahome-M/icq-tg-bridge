import jimm.Jimm;
import jimm.VideoLink;

public final class VideoLinkTest {
    private static void check(boolean ok, String message) {
        if (!ok) throw new AssertionError(message);
    }

    public static void main(String[] args) throws Exception {
        String url = "http://host:8080/s/session/v/Abc_123-token4567";
        String message = "[06.10 12:00] [видео](" + url + ") 2:05\nПодпись :)";
        java.lang.reflect.Method media = jimm.comm.Icq.class.getDeclaredMethod("mediaPairs", new Class[0]);
        media.setAccessible(true);
        int[] pairs = (int[]) media.invoke(null, new Object[0]);
        int mode = 0, audioActions = 0;
        for (int i = 0; i < pairs.length; i += 2) {
            if (pairs[i] == 20) mode = pairs[i + 1];
            if (pairs[i] == 24) audioActions = pairs[i + 1];
        }
        boolean v8 = VideoLinkTest.class.getResource("/jimm/CameraShot.class") != null;
        check(audioActions == (v8 ? 1 : 0), "wrong audio attachment capability for this build");
        check(mode == 3, "client must announce both video actions to the bridge");
        check(url.equals(VideoLink.url(message)), "video URL was not extracted");
        check(VideoLink.start(message) == message.indexOf("[видео]("), "wrong label position");
        check(message.substring(VideoLink.end(message)).equals(" 2:05\nПодпись :)"),
            "duration or caption was lost");
        check(VideoLink.visibleText(message).equals("[06.10 12:00] [видео] 2:05\nПодпись :)"),
            "video page URL must not create a separate Open URL action");
        check(VideoLink.visibleText(message + " https://example.com").endsWith("https://example.com"),
            "ordinary caption links must remain available");
        for (String plain : new String[] {null, "обычное сообщение", "[видео 2:05]",
                "[видео](javascript:alert)", "[видео](/v/token)", "[видео](http://host bad)",
                "[видео](http://host\n/v/token)", "[видео](http://host"}) {
            check(VideoLink.url(plain) == null, "invalid marker accepted: " + plain);
        }
        check("https://host/v/token".equals(VideoLink.url("[видео](https://host/v/token)")),
            "HTTPS video link was lost");
        check(url.equals(VideoLink.url("[видео](bad) " + message)), "invalid earlier marker hid the valid video");
        String longUrl = "http://host/" + new String(new char[2100]).replace('\0', 'a');
        check(VideoLink.start("[видео](" + longUrl.substring(0, 2048) + ")") == 0, "valid maximum-length video URL rejected");
        check(VideoLink.start("[видео](" + longUrl.substring(0, 2049) + ")") == -1, "oversized video URL accepted");
        VideoLink.open(VideoLink.url(message));
        check(url.equals(Jimm.openedUrl), "browser received a label or caption instead of the URL");
        String trackUrl = "http://host:8080/s/token/a/track.mp3";
        String audio = "[аудио](" + trackUrl + ")";
        check(trackUrl.equals(VideoLink.url(audio)), "full recording URL lost");
        check(VideoLink.visibleText(audio).equals("[аудио]"), "standalone audio link lost");
        check(VideoLink.visibleText(audio + "\n[аудио Song 2:05] Подпись").equals("[аудио Song 2:05] Подпись"),
                "audio label duplicated or caption lost");
        check(!VideoLink.hasVisibleURL(audio) && VideoLink.hasVisibleURL(audio + " Отсюда https://caption.test"),
                "full recording URL and ordinary caption links must have separate actions");
        String previewOnly = "[аудио]()\n[аудио Song]";
        check(VideoLink.start(previewOnly) == 0 && VideoLink.url(previewOnly) == null
                && VideoLink.visibleText(previewOnly).equals("[аудио Song]"),
                "music without HTTP must retain its marker but no browser action");
        check(VideoLink.start("Подпись: [аудио]()") == -1 && VideoLink.start("Подпись: " + audio) == -1,
                "a marker in an ordinary file caption was treated as a music attachment");
        check(VideoLink.url("[аудио](not-a-url)") == null, "malformed audio URL accepted");
        System.out.println("PASS: labelled video links preserve captions and open the exact browser URL");
    }
}
