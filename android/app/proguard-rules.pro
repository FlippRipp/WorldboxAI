# Keep Chaquopy and JS bridge annotations intact
-keep class com.chaquo.python.** { *; }
-keepclassmembers class com.worldbox.app.MainActivity$WorldBoxJsBridge {
    @android.webkit.JavascriptInterface <methods>;
}
