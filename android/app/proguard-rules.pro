# Retrofit/Gson models are read reflectively; keep them if minification is ever enabled.
-keep class com.costguard.android.data.model.** { *; }
