# Changelog

## 0.2.0

- A new, small app: one Chromium without a desktop, shown on a page of its own.
  About 270 MB to download instead of a build on your host, and no noVNC, port
  or password.
- The integration runs it: **Add integration → Google Find My Device → Sign in
  with Google** installs, opens and removes the app and imports the result.
- Works on a phone, with the phone's own keyboard and for screen lock patterns.
- Usually one Google sign-in instead of two. If Google asks for a second one, it
  must be for the same account: another account is refused, and nothing is
  saved.
- Requests for a passkey or security key are declined, so that Google offers
  another way.
- Only the person who opened the sign-in can see and use it until it is over.
- The options of the old app are gone.
- Optional, ticked on the sign-in page: fetch the owner-key versions of the
  account vault (`owner_key_versions`) with one more sign-in on Google's Find
  Hub page. Not tested with a real account yet.

## 0.1.3

- The add-on now checks for and copies the installed integration as root, so it
  also starts when `/homeassistant` is not readable for the login user
  (BSkando/GoogleFindMy-HA#260). The check for a symbolic link at
  `/share/googlefindmy` likewise runs as root. `/share` must still be
  accessible to the login user, because the sign-in writes there.

## 0.1.2

- The image no longer installs `beautifulsoup4`. Neither the add-on nor the
  integration uses it. No functional change.

## 0.1.1

- The project link of the add-on points to the upstream repository
  `BSkando/GoogleFindMy-HA`, where the add-on is installed from. No functional
  change.

## 0.1.0

- First version: runs the docker-login helper of the installed Google Find My
  Device integration and writes `secrets.json` to `/share/googlefindmy/`.
  Experimental, not tested on Home Assistant OS.
