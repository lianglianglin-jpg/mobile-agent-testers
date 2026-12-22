# Start from the state your app needs

An agent that meets a permission screen, an empty library or a login wall spends its session there, and the replay of its path stops there too. A fixture puts the phone in the right state first.

Add a file to `fixtures/`, for example `fixtures/ankidroid.json`. The first file whose `app_id` is the app under test is used:

```json
{
  "app_id": ["com.ichi2.anki", "com.ichi2.anki.debug"],
  "android": {
    "permissions": ["android.permission.POST_NOTIFICATIONS"],
    "appops": {"MANAGE_EXTERNAL_STORAGE": "allow"},
    "start_url": "https://example.com/welcome",
    "sms": [{"from": "+15550100", "text": "Your code is 123456"}]
  },
  "ios": {
    "permissions": ["photos", "location"],
    "start_url": "myapp://welcome",
    "push": [{"aps": {"alert": "Your order has shipped"}}]
  }
}
```

| Entry | When | What it does |
|---|---|---|
| `permissions` | before the app opens | `pm grant` on Android, `simctl privacy grant` on iOS (`photos`, `camera`, `location`...) |
| `appops` (Android) | before the app opens | the accesses given on a settings page, like "All files access" |
| `files` (Android) | before the app opens | `{"from": "deck.apkg", "to": "/sdcard/Download/deck.apkg"}`: a file of `fixtures/` copied to the phone's shared storage |
| `start_url` | right after the app opened | a deep link, opened in your app |
| `sms` (Android) | right after the app opened | a text message received by the emulator |
| `push` (iOS) | right after the app opened | a push notification, as its APNs payload |

An invalid file stops the run before any build. A command the phone refuses is counted in the log, as a warning, and the run goes on. The log shows counts only.

Before each replay the app's data is cleared, which also takes its permissions away: `permissions`, `appops` and `files` are then given again.

## A test account

Put how to sign in, as plain text, in a secret:

```bash
gh secret set TEST_ACCOUNT --body "E-mail: tester@example.com, password: ..."
```

The agent reads it from a file and is told never to write the password in its report. The model provider sees it and screenshots may show it, so use an account that exists only for tests, never a real one. Never put a password in `fixtures/`, which is in your repository.

## Limits

- Android push notifications are not covered: they go through your own Firebase project.
- There is no network mock. `block_hosts` cuts hosts, and `build_args` can point the build to a test server: [docs/configuration.md](configuration.md).
- `start_url`, `sms` and `push` are not part of the recorded path. A path that starts from one of them may stop at its first steps when it is replayed.
- The repair of a broken trace (`repair=N`) does not use fixtures yet.
- The web testers have no fixtures: start from the right address with `web_url`.
