# Browser Connection Troubleshooting Guide

This guide helps you resolve common browser connection issues with the kleinanzeigen-bot.

## ⚠️ Important: Chrome 136+ Security Changes (March 2025)

**If you're using Chrome 136 or later and remote debugging stopped working, this is likely the cause.**

Google implemented security changes in Chrome 136 that require `--user-data-dir` to be specified when using `--remote-debugging-port`. This prevents attackers from accessing the default Chrome profile and stealing cookies/credentials.

### Quick Fix

```bash
# Start Chrome with custom user data directory
chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug-profile
```

### In your config.yaml

```yaml
browser:
  arguments:
    - --remote-debugging-port=9222
    - --user-data-dir=/tmp/chrome-debug-profile  # Required for Chrome 136+
  user_data_dir: "/tmp/chrome-debug-profile"     # Must match the argument above
```

**The bot will automatically detect Chrome 136+ and provide clear error messages if your configuration is missing the required `--user-data-dir` setting.**

For more details, see [Chrome 136+ Security Changes](#5-chrome-136-security-changes-march-2025) below.

## Quick Diagnosis

Run the diagnostic command to automatically check your setup:

**For binary users:**

```bash
kleinanzeigen-bot diagnose
```

**For source users:**

```bash
pdm run app diagnose
```

This will check:

- Browser binary availability and permissions
- User data directory permissions
- Remote debugging port status
- Running browser processes
- Platform-specific issues
- **Chrome/Edge version detection and configuration validation**

**Automatic Chrome 136+ Validation:**
The bot automatically detects Chrome/Edge 136+ and validates your configuration. If you're using Chrome 136+ with remote debugging but missing the required `--user-data-dir` setting, you'll see clear error messages like:

```console
Chrome 136+ configuration validation failed: Chrome 136+ requires --user-data-dir
Please update your configuration to include --user-data-dir for remote debugging
```

The bot will also provide specific instructions on how to fix your configuration.

### Issue: Slow page loads or recurring TimeoutError

**Symptoms:**

- `_extract_category_from_ad_page` fails intermittently due to breadcrumb lookups timing out
- Captcha/SMS/GDPR prompts appear right after a timeout
- Requests to GitHub's API fail sporadically with timeout errors

**Solutions:**

1. Increase `timeouts.multiplier` in `config.yaml` (e.g., `2.0` doubles every timeout consistently).
1. Override specific keys under `timeouts` (e.g., `pagination_initial: 20.0`) if only a single selector is problematic.
1. For slow email verification prompts, raise `timeouts.email_verification`.
1. Keep `retry_enabled` on so that DOM lookups are retried with exponential backoff.
1. Attach `timing_data.json` when opening issues so maintainers can tune defaults from real-world timing evidence.
   - It is written automatically during runs when `diagnostics.timing_collection` is enabled (default: `true`, see `CONFIGURATION.md`).
   - Portable mode path: `./.temp/timing/timing_data.json`
   - User directories mode path: `~/.cache/kleinanzeigen-bot/timing/timing_data.json` (Linux), `~/Library/Caches/kleinanzeigen-bot/timing/timing_data.json` (macOS), or `%LOCALAPPDATA%\kleinanzeigen-bot\timing\timing_data.json` (Windows)
   - Which one applies depends on your installation mode: portable mode writes next to your config/current directory, user directories mode writes in OS-standard user paths. Check which path exists on your system, or see `CONFIGURATION.md#installation-modes` for mode selection details.

### Issue: Bot fails to detect existing login session

**Symptoms:**

- Bot re-logins despite being already authenticated
- Intermittent (50/50) login detection behavior
- More common with profiles unused for 20+ days

**How login detection works:**
The bot checks login status using a layered, DOM-first check (page elements only; no server-side auth probe):

1. **DOM check (preferred - stealthy)**: Checks for user profile elements in the page

   - Looks for `.mr-medium` element containing username
   - Falls back to `#user-email` ID
   - Reads the element's visible (selection-based) text first; if that is empty — e.g. on the redesigned start page, whose marker header is `display: none` below 768px viewport width — it falls back to the element's `textContent`
   - Uses the `login_detection` timeout (default: 10.0 seconds with effective timeout with retry/backoff)
   - Minimizes bot detection by avoiding JSON API requests that normal users wouldn't trigger

2. **Logged-out CTA check**: Looks for login call-to-action links when logged-in markers are not found

   - Looks for selectors like `a[href*="einloggen"]`
   - If selectors match with non-empty extracted text, detection result is logged out (`CTA_MATCH`)
   - `CTA_MATCH` means a logged-out CTA selector matched with non-empty text; this reason appears in debug logs and failed-login assertion context. Visibility is not explicitly verified in `_has_logged_out_cta()`, so hidden/footer/off-canvas elements could theoretically match. If unexpected, inspect all matching elements, including non-visible ones.

3. **Inconclusive detection**: If neither path yields evidence, result is not logged in with reason `SELECTOR_TIMEOUT`

   - `SELECTOR_TIMEOUT` means expected logged-in/logged-out selectors did not appear within timeout; this reason appears in debug logs and failed-login assertion context. If frequent, increase `timeouts.login_detection` or validate selectors.

4. **Diagnostics capture**: If detection remains inconclusive and `diagnostics.capture_on.login_detection` is enabled

   - Captures a screenshot and HTML dump for troubleshooting
   - Pauses for manual inspection if `diagnostics.pause_on_login_detection_failure` is enabled and running in an interactive terminal

**What `login_detection` controls:**

- Maximum time (seconds) to wait for user profile DOM elements when checking if already logged in
- Default: `10.0` seconds (effective timeout with retry/backoff)
- Used at startup before attempting login
- Note: With DOM-first order, this timeout applies to the primary DOM check path

**When to increase `login_detection`:**

- Frequent unnecessary re-logins despite being authenticated
- Slow or unstable network connection
- Using browser profiles that haven't been active for weeks

> **⚠️ PII Warning:** HTML dumps captured by diagnostics may contain your account email or other personally identifiable information. Review files in the diagnostics output directory before sharing them publicly.

**Example:**

```yaml
timeouts:
  login_detection: 15.0  # For slower networks or old sessions

# Enable diagnostics when troubleshooting login detection issues
diagnostics:
  capture_on:
    login_detection: true  # Capture artifacts on inconclusive detection
  pause_on_login_detection_failure: true  # Pause for inspection (interactive only)
  output_dir: "./diagnostics"  # Custom output directory (optional)
```

> **Migration note:** The legacy key `diagnostics.login_detection_capture` is no longer used. Switch to `diagnostics.capture_on.login_detection` as shown above. If you keep using the old key, login-detection diagnostics will not be triggered.

### Issue: Viewport too narrow (mobile layout)

**Symptoms:**

- The log contains `Browser viewport is only <n> pixels wide`
- `Timeout navigating to SSO login page after <n>s` — the bot clicks the `Meins` navigation entry, but its submenu never opens
- Clicks on elements that live in the page header have no effect, without raising an error

**Cause:** kleinanzeigen.de serves its mobile layout below a viewport width of **768 pixels**. The desktop `<header>` is then `display: none`, and the navigation entries used to reach the ad list are no longer rendered. The elements remain in the DOM, so lookups still resolve them and the click itself does not fail — it simply has no effect, and the follow-up click on the submenu then times out.

Login detection itself is **not** affected: `has_logged_in_marker` falls back to `textContent` (see [Issue: Bot fails to detect existing login session](#issue-bot-fails-to-detect-existing-login-session)), and the logged-out check matches a login link that sits outside the desktop header. A `SELECTOR_TIMEOUT` during login detection therefore has a different cause and should be investigated separately.

Windows commonly stay too narrow because the randomized resize is skipped when no configured `humanization.viewport_sizes` entry fits the available screen. The window then keeps its initial size, which on small displays (Xvfb, VNC, small VMs, CI) can be well below the breakpoint.

**Diagnosis:**

```bash
grep "Browser viewport is only" kleinanzeigen_bot.log
```

The width the browser actually reports can be checked in the browser console with `window.innerWidth` — that is the value CSS media queries evaluate against.

**Fix:** make sure the window is at least 768 pixels wide; 1024 or more is recommended, since the desktop header is a fixed 970 pixels wide and overflows narrower windows.

```yaml
browser:
  arguments:
    - --window-size=1024,1080  # used as-is; disables the viewport_sizes randomization

humanization:
  viewport_sizes:  # every entry should be at least 768px wide; the randomization never goes below that
    - 1920x1080
    - 1366x768
```

On headless, Xvfb or VNC setups the display geometry is the actual limit:

```bash
Xvnc -geometry 1024x1080
Xvfb :99 -screen 0 1024x1080x24
```

The bot only warns here and continues: ad pages and the login page render identically at any width, so runs that just download or extract ads keep working.

### Issue: The bot logs in again on every run

**Symptoms:**

- `Logging in...` appears in the log on every run, although an earlier run logged in successfully
- The login may end with `STILL_ON_PASSWORD_PAGE + IP_RANGE_BLOCKED` after a few runs

**Cause:** the login lives in the browser profile, and each run only reuses the profile it is configured with. With an empty `browser.user_data_dir` the bot falls back to a workspace-local profile:

- `--workspace-mode portable`: `<config dir>/.temp/browser-profile`
- `--workspace-mode xdg`: `<platformdirs.user_cache_dir("kleinanzeigen-bot")>/browser-profile`, e.g. `~/.cache/kleinanzeigen-bot/browser-profile` on Linux

If your session lives somewhere else — because another caller sets an absolute `user_data_dir`, or because `--config` resolves to a different directory — the run starts without those cookies and has to log in again.

**Diagnosis:** local browser runs log the profile they use; sessions connected through `--remote-debugging-port` log the session URL instead:

```bash
# portable workspace: the default log sits next to the config file
grep "Browser user data dir" kleinanzeigen_bot.log

# otherwise point at the log of that run: pass --logfile when starting the bot, or look in the
# workspace log (portable: <config dir>/<log_basename>.log, xdg: <XDG state dir>/<log_basename>.log)
```

If that path is not the profile holding your session, the run cannot reuse it.

**Fix:** point every invocation at the same profile, and keep the session:

```yaml
browser:
  user_data_dir: "/home/you/.local/share/kleinanzeigen-bot/browser-profile"
  use_private_window: false  # the default true adds --incognito, which keeps no cookies between runs
```

Also check `browser.arguments`: a `--user-data-dir=...` argument wins over `browser.user_data_dir` (the bot logs `using the argument value`), so remove it or make both point to the same directory.

**While the block page is shown:** do not keep retrying. Kleinanzeigen blocks the IP range temporarily and asks you to try again later, so repeated login attempts do not help — wait for the block to expire.

### Issue: Chrome asks to "Access other apps and services on this device"

This request comes from the website, not from the bot. The bot blocks it in browser profiles that it creates. In an existing profile, Chrome keeps asking if `use_private_window` is `true`, because the answer is lost when the window closes.

To block it permanently in an existing profile:

1. Set `use_private_window: false` in the `browser` section of your `config.yaml`. Remove `--incognito` and `--headless` from `browser.arguments` if they are there.
2. Run the bot and click "Block" when Chrome asks.
3. Set `use_private_window` back to `true` if you want. The block also applies to private windows.

If the bot connects to a browser that you started yourself (`--remote-debugging-port` in `browser.arguments`), these settings do not change that browser. Start it with a visible, non-private window and click "Block" there.

## Common Issues and Solutions

### Issue 1: "Failed to connect to browser" with "root" error

**Symptoms:**

- Error message mentions "One of the causes could be when you are running as root"
- Connection fails when using existing browser profiles

**Causes:**

1. Running the application as root user
1. Browser profile is locked or in use by another process
1. Insufficient permissions to access the browser profile
1. Browser is not properly started with remote debugging enabled

**Solutions:**

#### 1. Don't run as root

```bash
# ❌ Don't do this
sudo pdm run app publish

# ✅ Do this instead
pdm run app publish
```

#### 2. Close all browser instances

```bash
# On Linux/macOS
pkill -f chrome
pkill -f chromium
pkill -f msedge

# On Windows
taskkill /f /im chrome.exe
taskkill /f /im msedge.exe
```

#### 3. Remove user_data_dir temporarily

Edit your `config.yaml` and comment out or remove the `user_data_dir` line:

```yaml
browser:
  # user_data_dir: C:\Users\user\AppData\Local\Microsoft\Edge\User Data  # Comment this out
  profile_name: "Default"
```

#### 4. Start browser manually with remote debugging

```bash
# For Chrome (macOS)
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug-profile

# For Chrome (Linux)
google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug-profile

# For Chrome (Windows)
"C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir=C:\temp\chrome-debug-profile

# For Edge (macOS)
/Applications/Microsoft\ Edge.app/Contents/MacOS/Microsoft\ Edge --remote-debugging-port=9222 --user-data-dir=/tmp/edge-debug-profile

# For Edge (Linux/Windows)
msedge --remote-debugging-port=9222 --user-data-dir=/tmp/edge-debug-profile

# For Chromium (Linux)
chromium --remote-debugging-port=9222 --user-data-dir=/tmp/chromium-debug-profile
```

Then in your `config.yaml`:

```yaml
browser:
  arguments:
    - --remote-debugging-port=9222
    - --user-data-dir=/tmp/chrome-debug-profile  # Must match the command line
  user_data_dir: "/tmp/chrome-debug-profile"     # Must match the argument above
```

#### ⚠️ IMPORTANT: Chrome 136+ Security Requirement

Starting with Chrome 136 (March 2025), Google has implemented security changes that require `--user-data-dir` to be specified when using `--remote-debugging-port`. This prevents attackers from accessing the default Chrome profile and stealing cookies/credentials. See [Chrome's security announcement](https://developer.chrome.com/blog/remote-debugging-port?hl=de) for more details.

### Issue 2: "Browser process not reachable at 127.0.0.1:9222"

**Symptoms:**

- Port check fails when trying to connect to existing browser
- Browser appears to be running but connection fails

**Causes:**

1. Browser not started with remote debugging port
1. Port is blocked by firewall
1. Browser crashed or closed
1. Timing issue - browser not fully started
1. Browser update changed remote debugging behavior
1. Existing Chrome instance conflicts with new debugging session
1. **Chrome 136+ security requirement not met** (most common cause since March 2025)

**Solutions:**

#### 1. Verify browser is started with remote debugging

Make sure your browser is started with the correct flag:

```bash
# Check if browser is running with remote debugging
netstat -an | grep 9222  # Linux/macOS
netstat -an | findstr 9222  # Windows
```

#### 2. Start browser manually first

```bash
# Start browser with remote debugging
chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug

# Then run the bot
kleinanzeigen-bot publish  # For binary users
# or
pdm run app publish        # For source users
```

#### 3. macOS-specific: Chrome started but connection fails

If you're on macOS and Chrome is started with remote debugging but the bot still can't connect:

#### ⚠️ IMPORTANT: macOS Security Requirement

This is a Chrome/macOS security issue that requires a dedicated user data directory.

```bash
# Method 1: Use the full path to Chrome with dedicated user data directory
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome \
  --remote-debugging-port=9222 \
  --user-data-dir=/tmp/chrome-debug-profile \
  --disable-dev-shm-usage

# Method 2: Use open command with proper arguments
open -a "Google Chrome" --args \
  --remote-debugging-port=9222 \
  --user-data-dir=/tmp/chrome-debug-profile \
  --disable-dev-shm-usage

# Method 3: Check if Chrome is actually listening on the port
lsof -i :9222
curl http://localhost:9222/json/version
```

**⚠️ CRITICAL: You must also configure the same user data directory in your config.yaml:**

```yaml
browser:
  arguments:
    - --remote-debugging-port=9222
    - --user-data-dir=/tmp/chrome-debug-profile
    - --disable-dev-shm-usage
  user_data_dir: "/tmp/chrome-debug-profile"
```

**Common macOS issues:**

- Chrome/macOS security restrictions require a dedicated user data directory
- The `--user-data-dir` flag is **mandatory** for remote debugging on macOS
- Use `--disable-dev-shm-usage` to avoid shared memory issues
- The user data directory must match between manual Chrome startup and config.yaml

#### 4. Browser update issues

If it worked before but stopped working after a browser update:

```bash
# Check your browser version
# macOS
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome --version

# Linux
google-chrome --version

# Windows
"C:\Program Files\Google\Chrome\Application\chrome.exe" --version

# Close all browser instances first
pkill -f "Google Chrome"  # macOS/Linux
# or
taskkill /f /im chrome.exe  # Windows

# Start fresh with proper flags (see macOS-specific section above for details)
```

**After browser updates:**

- Chrome may have changed how remote debugging works
- Security restrictions may have been updated
- Try using a fresh user data directory to avoid conflicts
- Ensure you're using the latest version of the bot

#### 5. Chrome 136+ Security Changes (March 2025)

If you're using Chrome 136 or later and remote debugging stopped working:

**The Problem:**
Google implemented security changes in Chrome 136 that prevent `--remote-debugging-port` from working with the default user data directory. This was done to protect users from cookie theft attacks.

**The Solution:**
You must now specify a custom `--user-data-dir` when using remote debugging:

```bash
# ❌ This will NOT work with Chrome 136+
chrome --remote-debugging-port=9222

# ✅ This WILL work with Chrome 136+
chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug-profile
```

**In your config.yaml:**

```yaml
browser:
  arguments:
    - --remote-debugging-port=9222
    - --user-data-dir=/tmp/chrome-debug-profile  # Required for Chrome 136+
  user_data_dir: "/tmp/chrome-debug-profile"     # Must match the argument above
```

**Why this change was made:**

- Prevents attackers from accessing the default Chrome profile
- Protects cookies and login credentials
- Uses a different encryption key for the custom profile
- Makes debugging more secure

**For more information:**

- [Chrome's security announcement](https://developer.chrome.com/blog/remote-debugging-port?hl=de)
- [GitHub issue discussion](https://github.com/Second-Hand-Friends/kleinanzeigen-bot/issues/604)

#### 6. Check firewall settings

- Windows: Check Windows Defender Firewall
- macOS: Check System Preferences > Security & Privacy > Firewall
- Linux: Check iptables or ufw settings

#### 7. Use different port

Try a different port in case 9222 is blocked:

```yaml
browser:
  arguments:
    - --remote-debugging-port=9223
```

### Issue 3: Profile directory issues

**Symptoms:**

- Errors about profile directory not found
- Permission denied errors
- Profile locked errors

**Solutions:**

#### 1. Use temporary profile

```yaml
browser:
  user_data_dir: "/tmp/chrome-temp"  # Linux/macOS
  # user_data_dir: "C:\\temp\\chrome-temp"  # Windows
  profile_name: "Default"
```

#### 2. Check profile permissions

```bash
# Linux/macOS
ls -la ~/.config/google-chrome/
chmod 755 ~/.config/google-chrome/

# Windows
# Check folder permissions in Properties > Security
```

#### 3. Remove profile temporarily

```yaml
browser:
  # user_data_dir: ""  # Comment out or remove
  # profile_name: ""   # Comment out or remove
  use_private_window: true
```

### Issue 4: Platform-specific issues

#### Windows

- **Antivirus software**: Add browser executable to exclusions
- **Windows Defender**: Add folder to exclusions
- **UAC**: Run as administrator if needed (but not recommended)

#### macOS

- **Gatekeeper**: Allow browser in System Preferences > Security & Privacy
- **SIP**: System Integrity Protection might block some operations
- **Permissions**: Grant full disk access to terminal/IDE

#### Linux

- **Sandbox**: Add `--no-sandbox` to browser arguments
- **Root user**: Never run as root, use regular user
- **Display**: Ensure X11 or Wayland is properly configured

#### ptrace-restricted containers

Chrome and Brave can exit before startup in Docker or LXC containers without `CAP_SYS_PTRACE` when launched with Chromium's internal `--test-type` flag. Keep the normal default for desktop use, but disable only this warning-suppression flag in affected containers:

```yaml
browser:
  suppress_unsupported_flag_warning: false
```

#### Docker image: browser desktop

Unless `DISPLAY` is passed in or `VNC_DISABLE=1` is set, the Docker image starts a KasmVNC desktop and runs the bot (and its Chromium) on it. See [Installation using Docker](../README.md#installation-using-docker) for the setup.

- **Cannot open http://localhost:6080**: publish the port (`-p 127.0.0.1:6080:6080`). Bind it to `127.0.0.1` and use an SSH tunnel (`ssh -L 6080:localhost:6080 host`) instead of exposing it to the internet; the connection is plain HTTP.
- **Forgot the password**: `cat <data dir>/.vnc-password` (generated passwords only), or set `VNC_PASSWORD` to choose your own (at least 6 characters).
- **GPU**: the log line `Desktop rendering: ...` tells which mode is active. For hardware rendering pass `--device /dev/dri --group-add <render-gid>` (`getent group render`). `GPU_ACCELERATION=on` aborts if no usable render node exists, `off` forces software rendering. Without a GPU, Chromium renders WebGL with SwiftShader.
- **Permission errors on `/mnt/data`**: the bot runs as the owner of the data directory (`user`, UID 1000, for a new empty one) and as root only if the data directory contains root-owned files from an older image (the log says so). With `docker run --user <uid>:<gid>` make sure that user can write the directory, e.g. `chown -R <uid>:<gid> <data dir>` with the same IDs as in `--user` (`1000:1000` is the built-in `user`).
- **Sandbox**: Chromium keeps its sandbox when the container allows user namespaces and the bot does not run as root; otherwise it is started with `--no-sandbox` automatically.

## Configuration Examples

### Basic working configuration

```yaml
browser:
  arguments:
    - --disable-dev-shm-usage
    - --no-sandbox
  use_private_window: true
```

### Using existing browser

```yaml
browser:
  arguments:
    - --remote-debugging-port=9222
    - --user-data-dir=/tmp/chrome-debug-profile  # Required for Chrome 136+
  user_data_dir: "/tmp/chrome-debug-profile"     # Must match the argument above
  binary_location: "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"
```

### Using existing browser on macOS (REQUIRED configuration)

```yaml
browser:
  arguments:
    - --remote-debugging-port=9222
    - --user-data-dir=/tmp/chrome-debug-profile
    - --disable-dev-shm-usage
  user_data_dir: "/tmp/chrome-debug-profile"
  binary_location: "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
```

### Using specific profile

```yaml
browser:
  user_data_dir: "C:\\Users\\username\\AppData\\Local\\Google\\Chrome\\User Data"
  profile_name: "Profile 1"
  arguments:
    - --disable-dev-shm-usage
```

## Advanced Troubleshooting

### Check browser compatibility

```bash
# Test if browser can be started manually
# macOS
/Applications/Google\ Chrome.app/Contents/MacOS/Google\ Chrome --version
/Applications/Microsoft\ Edge.app/Contents/MacOS/Microsoft\ Edge --version

# Linux
google-chrome --version
msedge --version
chromium --version

# Windows
"C:\Program Files\Google\Chrome\Application\chrome.exe" --version
msedge --version
```

### Monitor browser processes

```bash
# Linux/macOS
ps aux | grep chrome
lsof -i :9222

# Windows
tasklist | findstr chrome
netstat -an | findstr 9222
```

### Debug with verbose logging

```bash
kleinanzeigen-bot -v publish  # For binary users
# or
pdm run app -v publish        # For source users
```

### Test browser connection manually

```bash
# Test if port is accessible
curl http://localhost:9222/json/version
```

## Manual login and SMS device verification

Run `kleinanzeigen-bot login --config=/path/to/config.yaml` in an interactive terminal.
The command opens a visible browser with the same profile as subsequent bot runs.
It requires a persistent, visible session and stops with an error otherwise: set `browser.use_private_window: false`
and remove `--headless`, `--incognito`, `--guest` and `--inprivate` from `browser.arguments`.
Enter your credentials and complete any CAPTCHA, SMS request ("Code senden"), SMS code entry, or email verification in that browser.
Then return to the terminal and press ENTER. The bot verifies the configured account and closes the browser to save the session.
The command never fills credentials, sends SMS, downloads ads, or publishes ads.
Your configured username must match the account you log into. Normal config validation still applies.

Keep the profile directory persistent and use that same directory for later commands.
Stop other bot/browser processes using it before starting; Chromium cannot share a profile between simultaneous processes.
If connecting to an externally managed browser via remote debugging, ensure that browser uses a persistent profile and close it yourself when finished.

### Docker

The standard Docker image includes a browser desktop (see the README), so no extra image is needed.
Stop scheduled bot runs first, mount the data directory containing your config and browser profile, and run `login` with an interactive terminal:

```bash
docker run --rm -it --shm-size=256m \
  -p 127.0.0.1:6080:6080 \
  -v /path/to/bot-data:/mnt/data \
  ghcr.io/second-hand-friends/kleinanzeigen-bot:latest login
```

Keep the browser profile persistent and use the same data directory for later runs, for example:

```yaml
browser:
  user_data_dir: /mnt/data/browser-profile
  use_private_window: false
```

Open `http://localhost:6080`, sign in as `user` with the password from the container log (or `/mnt/data/.vnc-password`),
and complete the login in the bot's Chromium. Then press ENTER in the container console. The container ends when the command completes.

The container needs an interactive terminal (`-it`) to read ENTER; do not run it with an automatic restart policy.
For a remote host, tunnel port 6080 over SSH or use an HTTPS reverse proxy; the desktop connection is not encrypted.

## Using an Existing Browser Window

By default a new browser process will be launched. To reuse a manually launched browser window/process, follow these steps:

1. Manually launch your browser from the command line with the `--remote-debugging-port=<NUMBER>` flag.
   You are free to choose an unused port number between 1025 and 65535, for example:

   - `chrome --remote-debugging-port=9222`
   - `chromium --remote-debugging-port=9222`
   - `msedge --remote-debugging-port=9222`

   This runs the browser in debug mode which allows it to be remote controlled by the bot.

   **⚠️ IMPORTANT: Chrome 136+ Security Requirement**

   Starting with Chrome 136 (March 2025), Google has implemented security changes that require `--user-data-dir` to be specified when using `--remote-debugging-port`. This prevents attackers from accessing the default Chrome profile and stealing cookies/credentials.

   **You must now use:**

   ```bash
   chrome --remote-debugging-port=9222 --user-data-dir=/path/to/custom/directory
   ```

   **And in your config.yaml:**

   ```yaml
   browser:
     arguments:
       - --remote-debugging-port=9222
       - --user-data-dir=/path/to/custom/directory
     user_data_dir: "/path/to/custom/directory"
   ```

   **The bot will automatically detect Chrome 136+ and validate your configuration. If validation fails, you'll see clear error messages with specific instructions on how to fix your configuration.**

1. In your config.yaml specify the same flags as browser arguments, for example:

   ```yaml
   browser:
     arguments:
     - --remote-debugging-port=9222
     - --user-data-dir=/tmp/chrome-debug-profile  # Required for Chrome 136+
     user_data_dir: "/tmp/chrome-debug-profile"   # Must match the argument above
   ```

1. When now publishing ads the manually launched browser will be re-used.

> NOTE: If an existing browser is used all other settings configured under `browser` in your config.yaml file will be ignored
> because they are only used to programmatically configure/launch a dedicated browser instance.
> This includes `use_private_window`: whether the login session is kept between runs depends on how you launched the browser
> and on its profile. Launch it without `--incognito` and with a permanent `--user-data-dir` to stay logged in.
>
> **Security Note:** This change was implemented by Google to protect users from cookie theft attacks. The custom user data directory uses a different encryption key than the default profile, making it more secure for debugging purposes.

## Getting Help

If you're still experiencing issues:

1. Run the diagnostic command: `kleinanzeigen-bot diagnose` (binary) or `pdm run app diagnose` (source)
1. Check the log file for detailed error messages
1. Try the solutions above step by step
1. Create an issue on GitHub with:
   - Output from the diagnose command
   - Your `config.yaml` (remove sensitive information)
   - Error messages from the log file
   - Operating system and browser version

## Prevention

To avoid browser connection issues:

1. **Don't run as root** - Always use a regular user account
1. **Close other browser instances** - Ensure no other browser processes are running
1. **Use temporary profiles** - Avoid conflicts with existing browser sessions
1. **Keep browser updated** - Use the latest stable version
1. **Check permissions** - Ensure proper file and folder permissions
1. **Monitor system resources** - Ensure sufficient memory and disk space


## SMS verification stages

Device verification may first ask you to request a code ("Wir senden dir …", "Code senden"),
then ask for an already sent code ("Wir haben dir gerade einen 6-stelligen Code …").
Both stages require manual completion in the browser. The bot pauses for either stage;
it does not click "Code senden" or read/submit SMS codes. Press ENTER in the terminal
only after completing verification. For a server/container, use the Docker image's browser
desktop (port 6080), a visible browser via X11 or the existing-browser setup above. A headless browser cannot display these controls.
