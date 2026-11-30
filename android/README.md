# CostGuard Android Mobile Application

The **CostGuard Android Mobile Application** provides real-time mobile observability, unit economics tracking, OpenTelemetry distributed trace inspection, and CI/CD policy regression alert monitoring on Android devices.

Developed for **AI DevOps (CSE 4011)** by **Nishchay Vashishtha**.

> **Status: not yet compiled by the author.** The Gradle 8.6 wrapper is committed and
> `.github/workflows/android.yaml` builds the app and runs the unit tests in CI (see below), but no
> local build has been done yet. The client reads only real backend data:
> metrics the server has not measured show "n/a", and alerts are saved gate verdicts from
> `GET /api/v1/comparisons` (failed or inconclusive). There is no push notification service.

---

## Key Mobile Features

1. **Live Observability & Unit Economics Dashboard**:
   - Real-time KPI cards: **P95 Latency**, **Time to First Token (TTFT)**, **Token Throughput (tok/s)**, and **Error Rate (%)**; TTFT is shown only when calls were streamed.
   - Traced spend and span counts; ECSO verdicts appear in the alerts feed (the per-report ECSO is in the web UI).
   - Real-time backend connectivity status indicator.

2. **Distributed OpenTelemetry Traces Explorer**:
   - Scrollable list of OTel traces with status badges (`OK` / `ERROR`), duration, token count, and cost.
   - Trace detail screen with **hierarchical span waterfalls** and visual latency flame bars (`workflow`, `retrieval`, `llm`, `evaluation`).

3. **CI/CD Policy Regression Alerts**:
   - Feed of saved comparisons whose gate verdict is `fail` or `inconclusive` (refreshed when the app loads data).

4. **Dynamic Endpoint & Sign-in Settings**:
   - Configure backend URL dynamically (e.g., `http://10.0.2.2:8000` for Android Emulator, `http://192.168.1.X:8000` for physical device over Wi-Fi, or the HTTPS URL of a deployed instance such as `https://136-82-191-177.sslip.io/`).
   - Optional username (default `admin`) and password for servers that require sign-in. The password is stored encrypted on the device.

---

## Technical Stack

- **Language**: Kotlin 1.9.23
- **UI Framework**: Android Jetpack Compose + Material 3 Design
- **Architecture**: Clean Architecture + MVVM (Model-View-ViewModel)
- **Async & State**: Kotlin Coroutines & `StateFlow`
- **Networking**: Retrofit 2.11.0 + OkHttp 4.12.0 + Gson
- **Secure storage**: `androidx.security:security-crypto` 1.1.0 (`EncryptedSharedPreferences`, Android Keystore)
- **Build**: Gradle 8.6 (wrapper), Android Gradle Plugin 8.4.0, JDK 17, compileSdk 34
- **Navigation**: Jetpack Navigation Compose

---

## Building & Running the App

### Option A: Via Android Studio
1. Open Android Studio.
2. Select **File > Open** and choose the `android/` directory in this repository.
3. Allow Gradle to sync.
4. Select an Android Emulator (API 34 / Android 14) or connect a physical Android device with USB debugging.
5. Click **Run > Run 'app'** (`Shift + F10`).

### Option B: Via Command Line (Gradle)
Requires JDK 17 and the Android SDK (platform 34; set `ANDROID_HOME` or `sdk.dir` in `local.properties`).
```bash
cd android
./gradlew testDebugUnitTest   # JVM unit tests (auth header, error messages, URL handling)
./gradlew assembleDebug
```
The compiled APK will be generated at:
```
android/app/build/outputs/apk/debug/app-debug.apk
```
Install on connected device:
```bash
adb install app/build/outputs/apk/debug/app-debug.apk
```

### CI
`.github/workflows/android.yaml` runs the unit tests and `assembleDebug` on every push or pull
request that touches `android/**`, validates the Gradle wrapper jar, and uploads the debug APK as the
`costguard-debug-apk` artifact.

### Gradle wrapper
`gradlew`, `gradlew.bat` and `gradle/wrapper/gradle-wrapper.jar` are the official Gradle 8.6 files.
The jar's SHA-256 is `d3b261c2820e9e3d8d639ed084900f11f4a86050a8f83342ade7b6bc9b0d2bdd` (matches
`https://downloads.gradle.org/distributions/gradle-8.6-wrapper.jar.sha256`), and
`gradle-wrapper.properties` pins the distribution with `distributionSha256Sum`. To upgrade, change
the version in both and re-verify the checksums.

---

## Connecting to CostGuard Backend

Ensure the CostGuard backend is running:
```bash
python -m uvicorn main:app --host 0.0.0.0 --port 8000
```

- **Android Emulator**: In the app settings screen, set URL to: `http://10.0.2.2:8000/`
- **Physical Device**: Set URL to your computer's local Wi-Fi IP address: `http://<YOUR_LAN_IP>:8000/`
- **Deployed instance**: Set URL to its public address: `https://<YOUR_COSTGUARD_HOST>/`

### Sign-in (servers that require it)
When the server runs with `COSTGUARD_AUTH_PASSWORD` set (the public deployment does), every route
except `/health`, `/api/v1/ready` and `/login` needs credentials. Enter the username (default
`admin`) and password in **Settings**; the app sends them as HTTP Basic auth and also asks for JSON
(`Accept: application/json`) so the server answers with 401 JSON instead of redirecting to the HTML
login page. A missing `https://` in the URL is added for you, and the URL and credentials are
remembered across restarts. Leave the password empty for a server without authentication (local,
Compose): no `Authorization` header is sent then.

- **401**: "Sign-in required or wrong password" - open Settings and enter the credentials.
- **429**: the server throttles failed sign-ins (10 per 15 minutes per client address) and answers
  429 until the window passes, even for correct credentials. A refresh stops after the first
  401/403/429 so a wrong password does not use up several attempts.
- If the managed certificate is still provisioning, the app reports "Secure connection failed".
- Over plain `http://` the password travels unencrypted (Settings shows a warning); use HTTPS beyond
  a local test. Cleartext traffic is allowed in the manifest only so emulator/LAN setups work.
- Credentials are never logged: HTTP logging is `BASIC` (method, URL, status) in debug builds only,
  off in release, and `Authorization`, `Cookie` and `Set-Cookie` headers are redacted.
- Credentials are stored with `EncryptedSharedPreferences` (Keystore-backed). `android:allowBackup`
  is off so the encrypted file is not copied into device backups. If the file ever cannot be
  decrypted, the app resets to the default settings.
