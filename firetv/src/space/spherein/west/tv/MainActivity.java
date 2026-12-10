package space.spherein.west.tv;

import android.app.Activity;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowManager;
import android.webkit.CookieManager;
import android.webkit.JsPromptResult;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

/**
 * West (west.spherein.space) for Fire TV / Android TV: the site in a full-screen WebView.
 *
 * The site's own tv.js does the work (focus ring, D-pad navigation, TV layout); this wrapper
 *  - gives it the whole screen, with no browser bars or pointer,
 *  - marks the browser as a TV ("SphereTV" in the user agent) and lets the page choose its width,
 *  - passes the remote's Back, Menu and media buttons to the page,
 *  - lets the page run the video players with the remote (below).
 *
 * The players: movies, shows and games play in other sites' players inside the page. A remote can't reach their
 * buttons, and they start muted. So the app puts a small script (FRAME_JS) into every frame of the page as it
 * loads: it unmutes the video, plays, pauses and seeks it on the page's command, and reports where it is. While
 * a player is open, the page asks for the remote's keys (prompt "westtvkeys:1") and draws its own controls; the
 * app then hands it every key but volume. "westtvtap:" asks for a tap in the middle of the player, which gets
 * past a player's click-to-play layer. Only the site's own top page can send these.
 */
public class MainActivity extends Activity {
    static final String HOME = "https://west.spherein.space/";

    WebView web;
    FrameLayout root;
    View fullscreenView;
    WebChromeClient.CustomViewCallback fullscreenCallback;
    private WebChromeClient chrome;
    boolean keysToPage;                   // a player is open on the page: it handles the remote itself
    boolean frameScript;                  // FRAME_JS is in place (the page shows the remote controls only then)

    /**
     * In every frame but the top one (the site): the largest video there answers {westtvCmd} messages from the
     * frame above, which pass on down to frames below when this one has no video. Play and pause go through the
     * player's own API where there is one (JW Player, the sports feeds): play() on its bare video element starts
     * nothing, the player then polls its playlist for ever and never fetches a segment. Each second it reports
     * {westtv:"status"} upward, through each frame in turn to the page. It keeps the sound on: players start
     * muted to be allowed to autoplay, and the TV remote has its own volume.
     */
    static final String FRAME_JS =
        "(function(){if(window.top===window||window.__westtv)return;window.__westtv=1;"
        + "function pick(){var vs=document.getElementsByTagName('video'),b=null,ba=0;for(var i=0;i<vs.length;i++){var v=vs[i],r=v.getBoundingClientRect(),a=r.width*r.height;"
        + "if(a>ba&&(v.readyState>0||v.currentSrc)){b=v;ba=a;}}return b;}"
        + "function loud(v){try{if(v.muted)v.muted=false;if(v.volume<1)v.volume=1;}catch(e){}}"
        + "function jw(){try{var j=window.jwplayer&&window.jwplayer();return j&&j.getState&&j.play&&j.pause?j:null;}catch(e){return null;}}"
        + "function play(v){var j=jw();if(j){try{j.play();return;}catch(e){}}try{var p=v.play();if(p&&p.catch)p.catch(function(){});}catch(e){}}"
        + "function pause(v){var j=jw();if(j){try{j.pause();return;}catch(e){}}v.pause();}"
        + "function kids(m){var f=document.getElementsByTagName('iframe');for(var i=0;i<f.length;i++){try{f[i].contentWindow.postMessage(m,'*');}catch(e){}}}"
        + "function mine(w){var f=document.getElementsByTagName('iframe');for(var i=0;i<f.length;i++){if(f[i].contentWindow===w)return true;}return false;}"
        + "addEventListener('message',function(e){var d=e.data;if(!d||typeof d!=='object')return;"
        + "if(d.westtvCmd){if(e.source!==parent)return;var v=pick();if(!v){kids(d);return;}var c=d.westtvCmd;loud(v);"
        + "if(c==='toggle'){if(v.paused)play(v);else pause(v);}else if(c==='play')play(v);else if(c==='pause')pause(v);"
        + "else if(c==='seek'&&isFinite(v.duration)){v.currentTime=Math.max(0,Math.min(v.duration-1,+d.t||0));}send(v);}"
        + "else if(d.westtv==='status'&&mine(e.source)){try{parent.postMessage(d,'*');}catch(x){}}},true);"
        + "function ahead(v){try{var b=v.buffered,t=v.currentTime;for(var i=0;i<b.length;i++){if(b.start(i)<=t+0.5&&b.end(i)>=t)return b.end(i)-t;}}catch(e){}return 0;}"
        + "function send(v){try{var q={};try{q=v.getVideoPlaybackQuality()||{};}catch(x){}"
        + "parent.postMessage({westtv:'status',t:v.currentTime||0,d:isFinite(v.duration)?v.duration:0,"
        + "paused:v.paused,waiting:v.readyState<3&&!v.paused,ended:v.ended,"
        + "w:v.videoWidth||0,h:v.videoHeight||0,ahead:ahead(v),drop:q.droppedVideoFrames||0,frames:q.totalVideoFrames||0,api:jw()?1:0},'*');}catch(e){}}"
        + "setInterval(function(){var v=pick();if(!v)return;if(!v.paused)loud(v);send(v);},1000);"
        + "})();";

    /** Play/pause, seek: straight to the video, wherever the focus is. */
    private static final String VIDEO =
        "(function(act){function find(d){var v=d.querySelectorAll('video');for(var i=0;i<v.length;i++){"
        + "var r=v[i].getBoundingClientRect();if(r.width>0&&r.height>0)return v[i];}"
        + "var f=d.querySelectorAll('iframe');for(var j=0;j<f.length;j++){try{var x=f[j].contentDocument&&find(f[j].contentDocument);"
        + "if(x)return x;}catch(e){}}return null;}"
        + "var v=find(document);if(!v)return;"
        + "if(act==='toggle'){v.paused?v.play():v.pause();}else if(act==='play'){v.play();}else if(act==='pause'){v.pause();}"
        + "else if(act==='ff'){v.currentTime+=10;}else if(act==='rw'){v.currentTime=Math.max(0,v.currentTime-10);}"
        + "})";

    /** Back: the page's own handling (close the player or a menu, go back a page); "exit" on the home page. */
    private static final String BACK =
        "(function(){try{if(window.TV&&TV.on&&TV.back){"
        + "var a=document.activeElement,typing=a&&/^(INPUT|TEXTAREA)$/.test(a.tagName);"
        + "var busy=document.body.classList.contains('watching')||document.querySelector('dialog[open],[aria-modal=\"true\"]');"
        + "if(location.hostname==='west.spherein.space'&&location.pathname==='/'&&!busy&&!typing)return 'exit';"
        + "if(typing){a.blur();TV.focusFirst();return 'ok';}"
        + "TV.back();return 'ok';}}catch(e){}return 'none';})()";

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        web = new WebView(this);
        web.setBackgroundColor(Color.rgb(27, 26, 24));
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        immersive();

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setDatabaseEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setUseWideViewPort(true);          // the page's viewport tag decides the width (tv.js asks for 1920)
        s.setLoadWithOverviewMode(true);
        s.setSupportZoom(false);
        s.setTextZoom(100);
        // https only, no local files: the app shows the site and its sign-in, nothing else.
        if (Build.VERSION.SDK_INT >= 21) s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);

        CookieManager cookies = CookieManager.getInstance();
        cookies.setAcceptCookie(true);
        // The movie and sports players are other sites inside the page, and some keep their state in cookies.
        if (Build.VERSION.SDK_INT >= 21) cookies.setAcceptThirdPartyCookies(web, true);

        try {
            if (androidx.webkit.WebViewFeature.isFeatureSupported(androidx.webkit.WebViewFeature.DOCUMENT_START_SCRIPT)) {
                androidx.webkit.WebViewCompat.addDocumentStartJavaScript(web, FRAME_JS, java.util.Collections.singleton("*"));
                frameScript = true;
            }
        } catch (Throwable e) {      // an older WebView: the players work as before, without the remote controls
            frameScript = false;
        }
        android.util.Log.i("WestTV", "player remote controls (frame script): " + frameScript);
        // SphereTV: the site's tv.js turns on its TV layout. WestTV/2: the page can run its players with the remote.
        s.setUserAgentString(s.getUserAgentString() + " SphereTV/1.0" + (frameScript ? " WestTV/2" : ""));

        // With ADB debugging switched on in the TV's developer options, the pages can be inspected over ADB
        // (chrome://inspect): that is how playback on the TV itself gets measured. Off otherwise.
        try {
            if (android.provider.Settings.Global.getInt(getContentResolver(), android.provider.Settings.Global.ADB_ENABLED, 0) == 1)
                WebView.setWebContentsDebuggingEnabled(true);
        } catch (Throwable e) { /* not inspectable, nothing else changes */ }

        web.setWebViewClient(new Client(this));
        chrome = new Chrome(this);
        web.setWebChromeClient(chrome);

        web.setFocusable(true);
        web.setFocusableInTouchMode(true);
        web.requestFocus();
        if (saved == null || web.restoreState(saved) == null) web.loadUrl(HOME);
    }

    void offline(String why) {
        String page = "<html><body style='margin:0;height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;"
            + "background:#1b1a18;color:#eee;font:28px sans-serif;text-align:center'>"
            + "<div style='font-size:40px;font-weight:bold'>Can't reach West</div>"
            + "<div style='margin-top:16px;color:#aaa'>" + why.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") + "</div>"
            + "<div style='margin-top:36px;color:#aaa'>Press OK or Menu to try again.</div></body></html>";
        keysToPage = false;
        web.loadDataWithBaseURL("about:offline", page, "text/html", "utf-8", null);
    }

    private boolean isOffline() {
        String url = web.getUrl();
        return url == null || url.startsWith("about:");
    }

    void immersive() {
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
    }

    /** A tap in the middle of the player frame: what a viewer's click would do (start, past the ad layer). */
    private static final String PLAYER_CENTER =
        "(function(){" + "var f=null;try{f=document.querySelector('#player .frame iframe');}catch(e){}"
        + "if(!f)return 'none';var r=f.getBoundingClientRect();"
        + "return JSON.stringify({x:(r.left+r.width/2)/innerWidth,y:(r.top+r.height/2)/innerHeight});})()";

    void tapPlayer() {
        web.evaluateJavascript(PLAYER_CENTER, new TapResult(this));
    }

    /** A tap at a point given as fractions of the WebView's size. */
    void tap(float fx, float fy) {
        float x = web.getWidth() * fx, y = web.getHeight() * fy;
        long t = android.os.SystemClock.uptimeMillis();
        android.view.MotionEvent d = android.view.MotionEvent.obtain(t, t, android.view.MotionEvent.ACTION_DOWN, x, y, 0);
        android.view.MotionEvent u = android.view.MotionEvent.obtain(t, t + 60, android.view.MotionEvent.ACTION_UP, x, y, 0);
        d.setSource(android.view.InputDevice.SOURCE_TOUCHSCREEN);
        u.setSource(android.view.InputDevice.SOURCE_TOUCHSCREEN);
        web.dispatchTouchEvent(d);
        web.dispatchTouchEvent(u);
        d.recycle();
        u.recycle();
    }

    void videoToggle() {
        video("toggle");
    }

    private void video(String act) {
        web.evaluateJavascript(VIDEO + "('" + act + "')", null);
    }

    /** From the page (see Chrome.onJsPrompt). */
    void command(String msg) {
        if (msg.startsWith("westtvkeys:")) keysToPage = msg.endsWith("1");
        else if (msg.startsWith("westtvtap:")) tapPlayer();
    }

    private static String keyName(int code) {
        switch (code) {
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
            case KeyEvent.KEYCODE_NUMPAD_ENTER: return "ok";
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE:
            case KeyEvent.KEYCODE_SPACE: return "playpause";
            case KeyEvent.KEYCODE_MEDIA_PLAY: return "play";
            case KeyEvent.KEYCODE_MEDIA_PAUSE:
            case KeyEvent.KEYCODE_MEDIA_STOP: return "pause";
            case KeyEvent.KEYCODE_DPAD_LEFT: return "left";
            case KeyEvent.KEYCODE_DPAD_RIGHT: return "right";
            case KeyEvent.KEYCODE_DPAD_UP: return "up";
            case KeyEvent.KEYCODE_DPAD_DOWN: return "down";
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD: return "ff";
            case KeyEvent.KEYCODE_MEDIA_REWIND: return "rw";
            case KeyEvent.KEYCODE_BACK: return "back";
            case KeyEvent.KEYCODE_MENU: return "menu";
            default: return null;
        }
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        int code = event.getKeyCode();
        boolean down = event.getAction() == KeyEvent.ACTION_DOWN;
        boolean first = down && event.getRepeatCount() == 0;
        switch (code) {
            // Volume never goes to the page: unhandled here, the window passes it to Fire TV's own volume
            // control (the TV over HDMI-CEC, or the stick's output). A page that claimed it would leave
            // the remote's volume buttons dead.
            case KeyEvent.KEYCODE_VOLUME_UP:
            case KeyEvent.KEYCODE_VOLUME_DOWN:
            case KeyEvent.KEYCODE_VOLUME_MUTE:
                return false;
            default:
                break;
        }
        if (keysToPage && fullscreenView == null && !isOffline()) {
            String name = keyName(code);
            if (name != null) {
                if (down) web.evaluateJavascript("try{window.westTV&&westTV.key('" + name + "'," + event.getRepeatCount() + ")}catch(e){}", null);
                return true;
            }
        }
        switch (code) {
            case KeyEvent.KEYCODE_BACK:
                if (first) back();
                return true;
            case KeyEvent.KEYCODE_MENU:          // Menu: load the page again
                if (first) { if (isOffline()) web.loadUrl(HOME); else web.reload(); }
                return true;
            case KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE: if (first) video("toggle"); return true;
            case KeyEvent.KEYCODE_MEDIA_PLAY:       if (first) video("play"); return true;
            case KeyEvent.KEYCODE_MEDIA_PAUSE:
            case KeyEvent.KEYCODE_MEDIA_STOP:       if (first) video("pause"); return true;
            case KeyEvent.KEYCODE_MEDIA_FAST_FORWARD: if (down) video("ff"); return true;   // held: keeps seeking
            case KeyEvent.KEYCODE_MEDIA_REWIND:       if (down) video("rw"); return true;
            case KeyEvent.KEYCODE_DPAD_CENTER:
            case KeyEvent.KEYCODE_ENTER:
                if (isOffline()) { if (first) web.loadUrl(HOME); return true; }
                break;
            default:
                break;
        }
        return super.dispatchKeyEvent(event);
    }

    private void back() {
        if (fullscreenView != null) { chrome.onHideCustomView(); return; }
        if (isOffline()) { finish(); return; }
        web.evaluateJavascript(BACK, new BackResult(this));
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) immersive();
    }

    @Override
    protected void onPause() {
        if (keysToPage) web.evaluateJavascript("try{window.westTV&&westTV.key('pause',0)}catch(e){}", null);
        video("pause");
        CookieManager.getInstance().flush();
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
        web.requestFocus();
        immersive();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    protected void onDestroy() {
        root.removeView(web);
        web.destroy();
        super.onDestroy();
    }
}

/* Top-level classes, not inner or anonymous ones: this SDK's d8 fails on nested classes compiled by a recent JDK. */
class Client extends WebViewClient {
    private final MainActivity app;
    Client(MainActivity app) { this.app = app; }

    /** Pages the app may show: the site, the spherein.space sign-in, and GitHub's sign-in. Anything else is ignored. */
    static boolean allowed(String url) {
        if (url == null) return false;
        android.net.Uri u = android.net.Uri.parse(url);
        String host = u.getHost() == null ? "" : u.getHost().toLowerCase(java.util.Locale.ROOT);
        if (!"https".equals(u.getScheme())) return false;
        return host.equals("west.spherein.space") || host.equals("auth.spherein.space") || host.equals("github.com");
    }

    @Override
    public boolean shouldOverrideUrlLoading(WebView view, String url) {   // Android before 7
        return !allowed(url);
    }

    @Override
    public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
        if (!request.isForMainFrame()) return false;   // the player frame is the site's own page
        return !allowed(request.getUrl().toString());
    }

    @Override
    public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
        app.keysToPage = false;      // a new page asks again once its player is up
    }

    @Override
    public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
        if (Build.VERSION.SDK_INT >= 23 && request.isForMainFrame()) app.offline(String.valueOf(error.getDescription()));
    }

    @Override
    public void onPageFinished(WebView view, String url) {
        CookieManager.getInstance().flush();
    }
}

class Chrome extends WebChromeClient {
    private final MainActivity app;
    Chrome(MainActivity app) { this.app = app; }

    /** prompt("westtv...") is the page talking to the app. Only the site's own top page counts: url is the calling
     *  frame's, so a player or ad frame inside the page can't use it. */
    @Override
    public boolean onJsPrompt(WebView view, String url, String message, String defaultValue, JsPromptResult result) {
        if (message == null || !message.startsWith("westtv")) return false;
        result.confirm("");
        String top = view.getUrl();
        if (url != null && url.startsWith(MainActivity.HOME) && top != null && top.startsWith(MainActivity.HOME)) app.command(message);
        return true;
    }

    @Override
    public void onShowCustomView(View view, CustomViewCallback callback) {   // the player's fullscreen button
        if (app.fullscreenView != null) { callback.onCustomViewHidden(); return; }
        app.fullscreenView = view;
        app.fullscreenCallback = callback;
        app.root.addView(view, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        app.web.setVisibility(View.GONE);
        app.immersive();
    }

    @Override
    public void onHideCustomView() {
        if (app.fullscreenView == null) return;
        app.root.removeView(app.fullscreenView);
        app.fullscreenView = null;
        app.web.setVisibility(View.VISIBLE);
        if (app.fullscreenCallback != null) app.fullscreenCallback.onCustomViewHidden();
        app.fullscreenCallback = null;
        app.web.requestFocus();
    }
}

/* Raw ValueCallback on purpose: d8 also fails on this class when it carries a generic signature. */
@SuppressWarnings({"rawtypes", "unchecked"})
class BackResult implements ValueCallback {
    private final MainActivity app;
    BackResult(MainActivity app) { this.app = app; }

    @Override
    public void onReceiveValue(Object result) {
        String value = result == null ? "" : result.toString();
        if (value.contains("exit")) app.finish();
        else if (value.contains("ok")) return;
        else if (app.web.canGoBack()) app.web.goBack();
        else app.finish();
    }
}

/* Raw ValueCallback on purpose (see BackResult). */
@SuppressWarnings({"rawtypes", "unchecked"})
class TapResult implements ValueCallback {
    private final MainActivity app;
    TapResult(MainActivity app) { this.app = app; }

    @Override
    public void onReceiveValue(Object result) {
        String v = result == null ? "" : result.toString().replace("\\\"", "\"").replace("\"{", "{").replace("}\"", "}");
        java.util.regex.Matcher m = java.util.regex.Pattern.compile("\"x\":([0-9.]+),\"y\":([0-9.]+)").matcher(v);
        if (m.find()) {
            try { app.tap(Float.parseFloat(m.group(1)), Float.parseFloat(m.group(2))); return; } catch (NumberFormatException e) { /* fall through */ }
        }
        app.videoToggle();
    }
}
