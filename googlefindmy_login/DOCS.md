# Google Find My Device login

This app does the one-time Google sign-in of the
[Google Find My Device integration](https://github.com/BSkando/GoogleFindMy-HA)
on Home Assistant OS and Supervised. You do not need to install or start it
yourself:

1. **Settings → Devices & services → Add integration → Google Find My Device →
   Sign in with Google**. The integration downloads the app (about 270 MB, about
   1 GB on disk) and opens the sign-in in a new tab.
2. Sign in to Google.
3. Enter the screen lock of your Android phone: PIN, password or pattern. It
   unlocks the key that decrypts locations. Google may ask for your password
   once more before this.
4. Go back to the setup. The app is removed again, unless you chose to keep it.

## Extra tracker keys (optional)

Some trackers use a newer key version than the one Google normally hands out.
Home Assistant tells you when it has such a tracker and cannot read it. Only
then tick **Also fetch extra tracker keys** at the bottom of the sign-in page,
at any time before you enter the screen lock.

After the screen lock the app then opens Google's Find Hub page, which asks you
to sign in once more: it has a sign-in of its own. Use the same account. The
keys are fetched as soon as you are in. **Skip this step** ends it without
them, and your sign-in is saved before the step starts, so nothing in it can
cost you the sign-in.

This step has not been tested with a real Google account yet.

If you close the sign-in tab, open it again from the setup window. If you close
the setup after signing in, add the integration again within an hour: it offers
to go on without a new sign-in.

## Which ways to sign in work

| Method | Works |
| --- | --- |
| Password | Yes |
| Tap **Yes** on your phone | Yes |
| Code from an authenticator app, a text message, a call or a printed list | Meant to work; not tested with a real account yet |
| Work or school account that signs in on the organisation's own page | Meant to work, not tested; pages that open a second window will not work |
| Passkey or security key | **Not supported yet.** Choose **Try another way** on Google's page |
| Account in the Advanced Protection Program, or with security keys only | **Not supported yet** |

Passkeys and security keys are tied to the browser and device in front of you.
Google's page runs in a browser on your Home Assistant, which cannot reach them.
The app declines Google's request so that the page offers the other ways.

If your account has no other way, run the login on a computer instead, as the
README of the integration describes, and choose **GoogleFindMyTools
secrets.json** in the setup.

## What happens to your data

- You type on Google's own page. It runs in a browser inside this app, on your
  Home Assistant, with an empty profile that is deleted afterwards.
- Your password, codes and screen lock are passed on to that page. They are not
  stored and not logged.
- They travel from your browser to your Home Assistant. If you open Home
  Assistant with `http://`, that part is not encrypted; the page warns you.
- Only Home Assistant administrators can open the page, and only the one who
  opened it first until the sign-in is over. It closes after 15 minutes.
- Only if you ask for the extra tracker keys, the app opens Google's Find Hub
  page after the screen lock. The key versions it fetches there stay locked
  with the Find Hub key; versions that this key does not open are left out.
- The result is an account token, the Find Hub key and, if fetched, these key
  versions. The app hands them over in
  `/share/googlefindmy/secrets.json`; the integration reads that file within
  seconds and deletes it.
- The integration keeps them in Home Assistant's own storage, so they are part
  of your backups. The token gives wide access to your Google account: protect
  your backups. To withdraw it, remove the device this sign-in added from the
  device list of your Google account.

The app can write to `/share` and has no access to your configuration. The
browser in it runs as a user without rights, but without Chromium's own sandbox,
which needs rights that an app does not have.

## License

GPL-3.0, like the integration, which is based on
[leonboe1/GoogleFindMyTools](https://github.com/leonboe1/GoogleFindMyTools).
